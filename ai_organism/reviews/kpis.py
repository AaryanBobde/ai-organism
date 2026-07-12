"""KPI collection.

Outcomes scoring (deterministic):
  base = sum(priority for tasks closed 'done')
       - 0.5 * sum(priority for tasks closed 'abandoned')
  norm_denom = max(5, 5 * num_terminal_tasks)
  outcomes  = clamp01(base / norm_denom)
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..db import connect


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _clamp01(x: float) -> float:
    if x < 0:
        return 0.0
    if x > 1:
        return 1.0
    return float(x)


@dataclass
class OutcomeBreakdown:
    done_count: int
    abandoned_count: int
    raw_score: float
    score: float | None  # None when no terminal tasks


class KPICollector:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def upsert(self, *, agent_id: str, period: str, metric: str, value: float) -> None:
        with connect(self.db_path) as c:
            c.execute(
                "DELETE FROM kpis WHERE agent_id=? AND period=? AND metric=?",
                (agent_id, period, metric),
            )
            c.execute(
                "INSERT INTO kpis (agent_id, period, metric, value) VALUES (?, ?, ?, ?)",
                (agent_id, period, metric, float(value)),
            )

    def get(self, *, agent_id: str, period: str, metric: str) -> float | None:
        with connect(self.db_path) as c:
            row = c.execute(
                "SELECT value FROM kpis WHERE agent_id=? AND period=? AND metric=?",
                (agent_id, period, metric),
            ).fetchone()
            return None if row is None else float(row["value"])

    def all_for(self, *, agent_id: str, period: str) -> dict[str, float]:
        with connect(self.db_path) as c:
            rows = c.execute(
                "SELECT metric, value FROM kpis WHERE agent_id=? AND period=?",
                (agent_id, period),
            ).fetchall()
            return {r["metric"]: float(r["value"]) for r in rows}

    def compute_outcomes(
        self,
        *,
        agent_id: str,
        start_ts: str | None,
        end_ts: str | None,
        min_outcome_tasks: int = 1,
    ) -> OutcomeBreakdown:
        clauses = ["owner_id=?", "status IN ('done', 'abandoned')"]
        params: list = [agent_id]
        if start_ts is not None:
            clauses.append("updated_ts >= ?")
            params.append(start_ts)
        if end_ts is not None:
            clauses.append("updated_ts <= ?")
            params.append(end_ts)
        # Also pull eval_score so verified outcomes count more
        # than self-closed ones. We do not BLOCK closure on missing eval —
        # too disruptive for legacy packs — but tasks WITHOUT a sibling
        # evaluator score are weighted at 0.5 to discourage self-grading.
        # Founder-sanctioned tasks (allow_no_evidence=1) keep full credit.
        sql = (f"SELECT status, priority, eval_score, evaluator_id, "
               f"allow_no_evidence "
               f"FROM tasks WHERE {' AND '.join(clauses)}")
        with connect(self.db_path) as c:
            rows = c.execute(sql, tuple(params)).fetchall()
        if not rows or len(rows) < max(1, int(min_outcome_tasks)):
            done_n = sum(1 for r in rows if r["status"] == "done") if rows else 0
            aban_n = sum(1 for r in rows if r["status"] == "abandoned") if rows else 0
            return OutcomeBreakdown(done_n, aban_n, 0.0, None)
        done = [r for r in rows if r["status"] == "done"]
        abandoned = [r for r in rows if r["status"] == "abandoned"]

        def _verified_weight(r) -> float:
            es = r["eval_score"] if "eval_score" in r.keys() else None
            if es is None:
                # Founder opted this task out of verification → full credit.
                if "allow_no_evidence" in r.keys() and r["allow_no_evidence"]:
                    return 1.0
                # Unverified self-close: half credit, per the documented
                # anti-gaming rule (a done task with no sibling eval_score
                # must not score like a verified one).
                return 0.5
            return _clamp01(float(es))

        done_weight = sum(r["priority"] * _verified_weight(r) for r in done)
        abandoned_weight = sum(r["priority"] for r in abandoned)
        raw = done_weight - 0.5 * abandoned_weight
        denom = max(5, 5 * len(rows))
        score = _clamp01(raw / denom)
        return OutcomeBreakdown(len(done), len(abandoned), raw, score)

    def compute_reports_growth(
        self,
        *,
        agent_id: str,
        start_ts: str | None,
        end_ts: str | None,
    ) -> float | None:
        """For managers only. Score = clamp01(0.5 + 0.1 * net_change + 0.05 * active_count).

        Returns None for agents with no reports in the window (signal-less).
        """
        with connect(self.db_path) as c:
            current = c.execute(
                "SELECT COUNT(*) AS n FROM agents WHERE manager_id=? AND status='active'",
                (agent_id,),
            ).fetchone()["n"]
            hires_during = c.execute(
                "SELECT COUNT(*) AS n FROM agents WHERE manager_id=? AND hire_date IS NOT NULL "
                "AND (? IS NULL OR hire_date >= ?) AND (? IS NULL OR hire_date <= ?)",
                (agent_id, start_ts, start_ts, end_ts, end_ts),
            ).fetchone()["n"]
            fires_during = c.execute(
                "SELECT COUNT(*) AS n FROM agents WHERE manager_id=? AND status='fired' "
                "AND fire_date IS NOT NULL "
                "AND (? IS NULL OR fire_date >= ?) AND (? IS NULL OR fire_date <= ?)",
                (agent_id, start_ts, start_ts, end_ts, end_ts),
            ).fetchone()["n"]
        if current == 0 and hires_during == 0 and fires_during == 0:
            return None
        net = hires_during - fires_during
        score = 0.5 + 0.1 * net + 0.05 * current
        return _clamp01(score)

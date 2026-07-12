"""Selection — fitness scoring and elite picking for breeding.

Fitness is the agent's last-finalized composite KPI for the period
under consideration (or the most recent prior period if none yet).
This re-uses the existing `kpis(metric='composite')` substrate, so
it inherits the verifiable-outcomes semantics.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..db import connect


@dataclass
class Elite:
    agent_id: str
    role: str
    rank: int
    fitness: float
    period: str
    status: str  # 'active' | 'fired'


def _previous_period(period: str) -> str | None:
    if not (period.startswith("P") and period[1:].isdigit()):
        return None
    n = int(period[1:])
    if n <= 1:
        return None
    return f"P{n - 1:04d}"


def compute_fitness(db_path: Path, agent_id: str, period: str) -> float | None:
    """Return the most-recent finalized composite for `agent_id` on or
    before `period`. Returns None when no signal has been recorded yet.
    """
    candidates = [period]
    p = _previous_period(period)
    while p is not None:
        candidates.append(p)
        p = _previous_period(p)
    with connect(db_path) as c:
        for cand in candidates:
            row = c.execute(
                "SELECT value FROM kpis "
                "WHERE agent_id=? AND period=? AND metric='composite'",
                (agent_id, cand),
            ).fetchone()
            if row is not None:
                return float(row["value"])
    return None


def top_elites_by_role(
    db_path: Path,
    *,
    role: str,
    period: str,
    limit: int = 2,
    include_fired: bool = True,
) -> list[Elite]:
    """Return up to `limit` highest-fitness agents in `role`, sorted desc.

    When fewer than `limit` agents have signal in `period`, the search
    walks backward through prior periods so a freshly opened vacancy
    can still find ancestors after a wave of fires. Fired agents are
    eligible by default — fitness encodes "what worked" regardless of
    current status.
    """
    seen: dict[str, Elite] = {}
    candidates = [period]
    p = _previous_period(period)
    # Walk back through prior periods (the inner loop stops early once `limit`
    # elites are found). Bounded so an ancient company can't build an unbounded
    # candidate list; the old `len(seen) < limit` guard here was dead — `seen`
    # is always empty at this point.
    while p is not None and len(candidates) < 256:
        candidates.append(p)
        p = _previous_period(p)
    with connect(db_path) as c:
        for cand in candidates:
            sql = (
                "SELECT k.agent_id, k.value, a.role, a.rank, a.status "
                "FROM kpis k JOIN agents a ON a.id = k.agent_id "
                "WHERE k.metric='composite' AND k.period=? AND a.role=?"
            )
            params: list = [cand, role]
            if not include_fired:
                sql += " AND a.status='active'"
            sql += " ORDER BY k.value DESC"
            for r in c.execute(sql, tuple(params)).fetchall():
                aid = r["agent_id"]
                if aid in seen:
                    continue
                seen[aid] = Elite(
                    agent_id=aid, role=r["role"], rank=int(r["rank"]),
                    fitness=float(r["value"]), period=cand, status=r["status"],
                )
                if len(seen) >= limit:
                    break
            if len(seen) >= limit:
                break
    return sorted(seen.values(), key=lambda e: e.fitness, reverse=True)[:limit]

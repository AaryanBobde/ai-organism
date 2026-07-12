"""Review-period orchestration."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..db import connect
from ..org import OrgRegistry
from ..util import write_audit
from .kpis import KPICollector
from .scoring import CompositeBreakdown, composite_score
from .store import ReviewStore


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def period_for_turn(turn_index: int, period_size: int) -> str:
    """1-indexed turn → period label like 'P0001'."""
    if turn_index < 1:
        raise ValueError("turn_index must be 1-indexed and >= 1")
    if period_size <= 0:
        raise ValueError("period_size must be positive")
    pn = (turn_index - 1) // period_size + 1
    return f"P{pn:04d}"


@dataclass
class PeriodWindow:
    period: str
    start_ts: str | None
    end_ts: str | None


class ReviewPeriod:
    def __init__(
        self,
        *,
        paths,
        registry: OrgRegistry,
        period: str,
        start_ts: str | None = None,
        end_ts: str | None = None,
        composite_weights: dict[str, float] | None = None,
        min_components: int = 1,
        min_outcome_tasks: int = 1,
    ) -> None:
        self.paths = paths
        self.registry = registry
        self.window = PeriodWindow(period, start_ts, end_ts)
        self.kpis = KPICollector(paths.db_path)
        self.reviews = ReviewStore(paths.db_path)
        self.composite_weights = composite_weights
        self.min_components = max(1, int(min_components))
        self.min_outcome_tasks = max(1, int(min_outcome_tasks))

    @classmethod
    def from_turn_range(
        cls,
        *,
        paths,
        registry: OrgRegistry,
        period: str,
        start_turn_id: int | None = None,
        end_turn_id: int | None = None,
    ) -> "ReviewPeriod":
        start_ts: str | None = None
        end_ts: str | None = None
        with connect(paths.db_path) as c:
            if start_turn_id is not None:
                row = c.execute("SELECT ts FROM turns WHERE id=?", (start_turn_id,)).fetchone()
                if row:
                    start_ts = row["ts"]
            if end_turn_id is not None:
                row = c.execute("SELECT ts FROM turns WHERE id=?", (end_turn_id,)).fetchone()
                if row:
                    end_ts = row["ts"]
        return cls(paths=paths, registry=registry, period=period, start_ts=start_ts, end_ts=end_ts)

    def collect_kpis(self) -> dict[str, dict[str, float | None]]:
        out: dict[str, dict[str, float | None]] = {}
        for a in self.registry.all_active():
            ob = self.kpis.compute_outcomes(
                agent_id=a.id, start_ts=self.window.start_ts, end_ts=self.window.end_ts,
                min_outcome_tasks=self.min_outcome_tasks,
            )
            outcomes = ob.score
            if outcomes is not None:
                self.kpis.upsert(
                    agent_id=a.id, period=self.window.period, metric="outcomes", value=outcomes
                )
            rg = self.kpis.compute_reports_growth(
                agent_id=a.id, start_ts=self.window.start_ts, end_ts=self.window.end_ts
            )
            if rg is not None:
                self.kpis.upsert(
                    agent_id=a.id, period=self.window.period, metric="reports_growth", value=rg
                )
            out[a.id] = {"outcomes": outcomes, "reports_growth": rg}
        return out

    def finalize(self) -> dict[str, CompositeBreakdown]:
        results: dict[str, CompositeBreakdown] = {}
        for a in self.registry.all_active():
            br = composite_score(
                db_path=self.paths.db_path, agent_id=a.id, period=self.window.period,
                weights=self.composite_weights, min_components=self.min_components,
            )
            if br.score is not None:
                self.kpis.upsert(
                    agent_id=a.id, period=self.window.period, metric="composite", value=br.score
                )
                self._record_genome_outcome(a.id, br.score)
            results[a.id] = br
        with connect(self.paths.db_path) as c:
            write_audit(
                c, event="review.period.finalize", actor_id=None,
                payload={"period": self.window.period, "scored": len(results)},
            )
        return results

    def _record_genome_outcome(self, agent_id: str, score: float) -> None:
        """Fold an agent's composite into the fitness of the genome it ran.

        Best-effort: the genome substrate is optional (organism may be disabled),
        and a telemetry write must never break review finalization.
        """
        try:
            from ..organism.genome import GenomeStore
            store = GenomeStore(self.paths.db_path)
            genome = store.for_agent(agent_id)
            if genome is not None:
                store.record_outcome(genome.id, float(score))
        except Exception:  # pragma: no cover - defensive
            pass

    def request_manager_reviews(self, bus) -> int:
        """Founder-driven nudge: ask each manager to review each direct report."""
        count = 0
        for a in self.registry.all_active():
            if a.manager_id is None:
                continue
            mgr = self.registry.get(a.manager_id)
            if mgr is None:
                continue
            bus.send(
                sender_id=None,
                recipient_id=mgr.id,
                kind="review.request",
                subject=f"Review {a.name} for {self.window.period}",
                body=(
                    f"Please review your direct report {a.name} ({a.id}) for period "
                    f"{self.window.period}. Use review.manager to=\"{a.id}\" "
                    f"period=\"{self.window.period}\" score=<0..1> rubric=\"...\" notes=\"...\""
                ),
            )
            count += 1
        return count

"""Org evolution: KPI-driven team split / merge / role introduction.

Read-only proposer (`propose`) + idempotent applier (`apply`). Evolution is
**opt-in per company** via `CompanyConfig.evolution_enabled` (default: False)
so existing tests/seeds are unaffected.

Action kinds:
  * `split_team`  — manager has more than `max_span` reports. Open a NEW
                    lead vacancy under the manager so a successor manager
                    can be hired to absorb half the load. (We do not
                    pre-reassign reports here — `fill_open_vacancies` hires
                    a new lead, the reports can then be re-parented by
                    promotion/CLI in a follow-up.)
  * `merge_team`  — manager has 0 active reports AND below-threshold
                    composite. Reassign reports (none, by definition) up to
                    grandparent, fire the manager (vacancy auto-opens for
                    the role). Skipped if manager is the CEO (manager_id is
                    None) or if `min_span > 0` reports can be reassigned.
  * `new_role`    — composite > 0.85 across two consecutive periods AND
                    `roles_introducible=True` in CompanyConfig. Opens a
                    vacancy at the agent's role+rank under the same
                    manager (mentorship slot). The model can then propose
                    a fresh role yaml via the self-rewrite tool if a
                    differentiated role is desired. Conservative: doesn't
                    invent role names automatically.

Idempotence: each applied action is logged as
`audit_log event='evolution.applied'` with payload `{period, kind, target_id}`.
Re-applying the same period skips already-applied (period, kind, target_id)
tuples.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..db import connect
from ..util import now_iso, write_audit
from .registry import OrgRegistry


@dataclass
class EvolutionAction:
    kind: str           # 'split_team' | 'merge_team' | 'new_role' | 'noop'
    target_id: str      # agent_id or role-name for new_role
    detail: str = ""
    vacancy_id: int | None = None


@dataclass
class EvolutionConfig:
    enabled: bool = False
    max_span: int = 7              # > this many reports => split
    min_span: int = 0              # < this many reports + low score => merge
    merge_score_threshold: float = 0.40
    new_role_score_threshold: float = 0.85
    roles_introducible: bool = False


def _composite(c, agent_id: str, period: str) -> float | None:
    row = c.execute(
        "SELECT value FROM kpis WHERE agent_id=? AND period=? AND metric='composite'",
        (agent_id, period),
    ).fetchone()
    return float(row["value"]) if row else None


def _previous_period(period: str) -> str | None:
    if not (period.startswith("P") and period[1:].isdigit()):
        return None
    n = int(period[1:])
    if n <= 1:
        return None
    return f"P{n - 1:04d}"


class OrgEvolution:
    def __init__(
        self,
        *,
        paths,
        registry: OrgRegistry,
        config: EvolutionConfig | None = None,
    ) -> None:
        self.paths = paths
        self.registry = registry
        self.config = config or EvolutionConfig()

    # ------------------------------------------------------------------
    # propose
    # ------------------------------------------------------------------

    def propose(self, period: str) -> list[EvolutionAction]:
        """Pure read; returns a list of recommended actions for the period."""
        if not self.config.enabled:
            return []
        actions: list[EvolutionAction] = []
        agents = self.registry.all_active()
        with connect(self.paths.db_path) as c:
            # Pre-fetch report counts.
            counts = {a.id: 0 for a in agents}
            rows = c.execute(
                "SELECT manager_id, COUNT(*) AS n FROM agents "
                "WHERE status='active' AND manager_id IS NOT NULL GROUP BY manager_id"
            ).fetchall()
            for r in rows:
                counts[r["manager_id"]] = int(r["n"])

            prev = _previous_period(period)
            for a in agents:
                span = counts.get(a.id, 0)
                comp = _composite(c, a.id, period)

                # split
                if span > self.config.max_span:
                    actions.append(EvolutionAction(
                        kind="split_team", target_id=a.id,
                        detail=f"span={span} > max_span={self.config.max_span}",
                    ))
                    continue

                # merge: a manager-rank role with no active reports + low score.
                # We treat "manager-ish" as anyone whose role yaml hands out
                # `can_assign_to`; a cheaper heuristic: managed at least 1 in
                # the past, signaled by reports_growth metric existing.
                if span <= self.config.min_span and a.manager_id is not None and comp is not None \
                        and comp < self.config.merge_score_threshold:
                    rg = c.execute(
                        "SELECT value FROM kpis WHERE agent_id=? AND period=? AND metric='reports_growth'",
                        (a.id, period),
                    ).fetchone()
                    if rg is not None:
                        actions.append(EvolutionAction(
                            kind="merge_team", target_id=a.id,
                            detail=f"span={span}, composite={comp:.3f} < {self.config.merge_score_threshold}",
                        ))

                # new_role: high performer two periods running.
                if self.config.roles_introducible and comp is not None \
                        and comp >= self.config.new_role_score_threshold and prev is not None:
                    prev_comp = _composite(c, a.id, prev)
                    if prev_comp is not None and prev_comp >= self.config.new_role_score_threshold:
                        actions.append(EvolutionAction(
                            kind="new_role", target_id=a.id,
                            detail=f"composite {comp:.3f} (prev {prev_comp:.3f}) at role {a.role}",
                        ))
        return actions

    # ------------------------------------------------------------------
    # apply
    # ------------------------------------------------------------------

    def _previously_applied(self, period: str, kind: str, target_id: str) -> bool:
        # The structured event table is authoritative; fall back to an
        # audit_log scan for pre-migration rows.
        with connect(self.paths.db_path) as c:
            row = c.execute(
                "SELECT 1 FROM evolution_events "
                "WHERE period=? AND kind=? AND target_id=? LIMIT 1",
                (period, kind, target_id),
            ).fetchone()
            if row is not None:
                return True
            legacy = c.execute(
                "SELECT id FROM audit_log WHERE event='evolution.applied' "
                "AND detail LIKE ? AND detail LIKE ? AND detail LIKE ? LIMIT 1",
                (f'%"period": "{period}"%', f'%"kind": "{kind}"%',
                 f'%"target_id": "{target_id}"%'),
            ).fetchone()
        return legacy is not None

    def _record_applied(self, period: str, action: EvolutionAction) -> None:
        with connect(self.paths.db_path) as c:
            c.execute(
                "INSERT OR IGNORE INTO evolution_events "
                "(period, kind, target_id, ts, detail) VALUES (?, ?, ?, ?, ?)",
                (period, action.kind, action.target_id, now_iso(), action.detail),
            )
            write_audit(
                c, event="evolution.applied", actor_id=None,
                payload={"period": period, "kind": action.kind,
                         "target_id": action.target_id,
                         "detail": action.detail,
                         "vacancy_id": action.vacancy_id},
            )

    def apply(self, period: str, actions: list[EvolutionAction] | None = None) -> list[EvolutionAction]:
        if not self.config.enabled:
            return []
        actions = actions if actions is not None else self.propose(period)
        applied: list[EvolutionAction] = []
        for a in actions:
            if self._previously_applied(period, a.kind, a.target_id):
                continue
            agent = self.registry.get(a.target_id)

            if a.kind == "split_team":
                if agent is None or agent.status != "active":
                    continue
                vid = self.registry.open_vacancy(
                    role=agent.role, rank=agent.rank, manager_id=agent.manager_id,
                    reason=f"split_team: {a.detail}",
                )
                a.vacancy_id = vid
                self._record_applied(period, a)
                applied.append(a)

            elif a.kind == "merge_team":
                if agent is None or agent.status != "active":
                    continue
                # Reparent any stragglers up to the grandparent, then fire.
                self.registry.reassign_reports(agent.id, agent.manager_id)
                # Fire (no archive — this is reorg, not perf-fire); reports already moved.
                self.registry.fire(agent.id, reason=f"merge_team: {a.detail}")
                vid = self.registry.open_vacancy(
                    role=agent.role, rank=agent.rank, manager_id=agent.manager_id,
                    reason=f"merge_team backfill (paused): {a.detail}",
                )
                a.vacancy_id = vid
                self._record_applied(period, a)
                applied.append(a)

            elif a.kind == "new_role":
                if agent is None or agent.status != "active":
                    continue
                vid = self.registry.open_vacancy(
                    role=agent.role, rank=agent.rank, manager_id=agent.manager_id,
                    reason=f"new_role mentorship slot: {a.detail}",
                )
                a.vacancy_id = vid
                self._record_applied(period, a)
                applied.append(a)

            # 'noop' or unknown -> skip silently.

        with connect(self.paths.db_path) as c:
            write_audit(c, event="evolution.apply", actor_id=None,
                        payload={"period": period, "actions": len(applied)})
        return applied

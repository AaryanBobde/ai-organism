"""Promotion / demotion / firing / hiring engine.

Reads finalized composite scores from `kpis(metric='composite')` for a given
period and applies structural changes:

  * composite >= T_PROMOTE       → promote (if a higher-rank vacancy exists)
  * T1_DEMOTE  <= s < T_PROMOTE  → no action
  * T2_FIRE    <= s < T1_DEMOTE  → demote (rank+=1, role swap if mapping known;
                                  if no lower role, fire-with-cause)
  * s < T2_FIRE                  → strike. If the previous period also recorded
                                  a strike, fire. Otherwise record a strike.

Side effects of firing:
  - Memory archived to data/archive/<id>/ (via OrgRegistry.archive).
  - Reports re-parented to the fired agent's manager (or None for the CEO).
  - A vacancy row is opened for (role, manager_id, rank).

Side effects of promotion:
  - Agent's old role+manager becomes a NEW vacancy (so the team underneath
    can be backfilled by the next `fill_open_vacancies` call).

Order of operations within a single .apply():
  fire → demote → promote (so promotions can fill freshly opened vacancies).

Idempotence:
  Each action recorded as `audit_log event='promotion.applied'` with payload
  `{period, agent_id, kind}`. Re-running .apply(period) skips any (period,
  agent_id, kind) already recorded.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..config import RoleTemplate
from ..db import connect
from ..reviews.kpis import KPICollector
from ..util import now_iso, write_audit
from .registry import AgentRecord, OrgRegistry, Vacancy


# Role -> the role that an agent in this role is demoted into.
DEFAULT_DEMOTION_MAP: dict[str, str] = {
    "ceo": "cto",
    "cto": "engineering_manager",
    "coo": "operations_specialist",
    "cmo": "marketer",
    "engineering_manager": "senior_engineer",
    "research_lead": "researcher",
    "senior_engineer": "engineer",
    "engineer": "intern",
}


@dataclass
class Action:
    kind: str  # 'promote' | 'demote' | 'fire' | 'strike' | 'spared' | 'noop'
    agent_id: str
    detail: str = ""
    score: float | None = None
    vacancy_id: int | None = None


@dataclass
class PromotionResult:
    period: str
    actions: list[Action] = field(default_factory=list)


class PromotionEngine:
    # Class-level defaults; callers can override per-instance via kwargs.
    T_PROMOTE: float = 0.75
    T1_DEMOTE: float = 0.30
    T2_FIRE: float = 0.20

    def __init__(
        self,
        *,
        paths,
        registry: OrgRegistry,
        role_templates: dict[str, RoleTemplate],
        demotion_map: dict[str, str] | None = None,
        thresholds: tuple[float, float, float] | None = None,
        population=None,
        economy=None,
        starvation_threshold: float = -10_000.0,
    ) -> None:
        self.paths = paths
        self.registry = registry
        self.role_templates = role_templates
        self.demotion_map = demotion_map or DEFAULT_DEMOTION_MAP
        self.kpis = KPICollector(paths.db_path)
        # Optional ecosystem guard (ai_organism.organism.population.PopulationDynamics).
        # When None — as in raw selection unit tests — firing is unguarded
        # (legacy). When supplied, fires are filtered through carrying capacity,
        # the extinction floor and niche protection so a bad period can't wipe
        # the company.
        self.population = population
        # Optional energy economy (ai_organism.organism.economy.EnergyLedger).
        # When supplied, agents starving below `starvation_threshold` join the
        # fire candidates — subject to the same population guard.
        self.economy = economy
        self.starvation_threshold = float(starvation_threshold)
        if thresholds is not None:
            self.T_PROMOTE, self.T1_DEMOTE, self.T2_FIRE = (
                float(thresholds[0]), float(thresholds[1]), float(thresholds[2])
            )

    # ---------------- helpers ----------------

    def _composite(self, agent_id: str, period: str) -> float | None:
        return self.kpis.get(agent_id=agent_id, period=period, metric="composite")

    def _has_strike(self, agent_id: str, period: str) -> bool:
        return self.kpis.get(agent_id=agent_id, period=period, metric="strike") is not None

    def _record_strike(self, agent_id: str, period: str) -> None:
        self.kpis.upsert(agent_id=agent_id, period=period, metric="strike", value=1.0)
        with connect(self.paths.db_path) as c:
            write_audit(c, event="strike", actor_id=None,
                        payload={"agent_id": agent_id, "period": period})

    def _previous_period(self, period: str) -> str | None:
        if not (period.startswith("P") and period[1:].isdigit()):
            return None
        n = int(period[1:])
        if n <= 1:
            return None
        return f"P{n - 1:04d}"

    def _previously_applied(self, period: str, agent_id: str, kind: str) -> bool:
        # The authoritative source is the structured event table.
        # Falls back to an audit_log scan to honour pre-migration rows.
        with connect(self.paths.db_path) as c:
            row = c.execute(
                "SELECT 1 FROM promotion_events "
                "WHERE period=? AND agent_id=? AND kind=? LIMIT 1",
                (period, agent_id, kind),
            ).fetchone()
            if row is not None:
                return True
            legacy = c.execute(
                "SELECT id FROM audit_log "
                "WHERE event='promotion.applied' "
                "  AND detail LIKE ? AND detail LIKE ? AND detail LIKE ? "
                "LIMIT 1",
                (
                    f'%"period": "{period}"%',
                    f'%"agent_id": "{agent_id}"%',
                    f'%"kind": "{kind}"%',
                ),
            ).fetchone()
        return legacy is not None

    def _record_applied(self, period: str, action: Action) -> None:
        with connect(self.paths.db_path) as c:
            # Structured idempotence: UNIQUE PK guarantees a
            # second apply for the same (period, agent, kind) is a no-op.
            c.execute(
                "INSERT OR IGNORE INTO promotion_events "
                "(period, agent_id, kind, ts, score, detail) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (period, action.agent_id, action.kind, now_iso(),
                 action.score, action.detail),
            )
            write_audit(
                c, event="promotion.applied", actor_id=None,
                payload={"period": period, "agent_id": action.agent_id,
                         "kind": action.kind, "detail": action.detail,
                         "score": action.score, "vacancy_id": action.vacancy_id},
            )

    def _open_vacancy_for(self, agent: AgentRecord, reason: str) -> int:
        return self.registry.open_vacancy(
            role=agent.role, rank=agent.rank, manager_id=agent.manager_id, reason=reason
        )

    # ---------------- core actions ----------------

    def _filter_fires(
        self, candidates: list[tuple[AgentRecord, float]]
    ) -> tuple[set[str], dict[str, str]]:
        """Ask the ecosystem guard which fire candidates may be removed.

        Returns ``(allowed_ids, {denied_id: reason})``. With no guard configured,
        every candidate is allowed (legacy behavior).
        """
        if self.population is None:
            return ({a.id for a, _ in candidates}, {})
        from ..organism.population import FireCandidate
        cands = [
            FireCandidate(agent_id=a.id, role=a.role, score=s)
            for a, s in candidates
        ]
        res = self.population.permit_fires(cands)
        return (set(res.permitted), {v.agent_id: v.reason for v in res.denied})

    def _do_fire(self, agent: AgentRecord, reason: str) -> Action:
        # Reparent reports to the fired agent's manager (could be None).
        self.registry.reassign_reports(agent.id, agent.manager_id)
        # Archive memory directory (also flips status='fired' atomically).
        self.registry.archive(self.paths, agent.id, reason=reason)
        # Open a vacancy for the role.
        vid = self._open_vacancy_for(agent, reason=f"fire: {reason}")
        return Action("fire", agent.id, detail=reason, vacancy_id=vid)

    def _do_demote(self, agent: AgentRecord, period: str,
                   score: float | None = None) -> Action:
        target = self.demotion_map.get(agent.role)
        if target is None or target not in self.role_templates:
            # No lower role to demote into → this would be a fire. Route it
            # through the same ecosystem guard so a bottom-rung role's last cell
            # (e.g. the only intern) is protected, not silently removed.
            allowed, reasons = self._filter_fires([(agent, score or 0.0)])
            if agent.id in allowed:
                return self._do_fire(agent, reason=f"no demotion target from {agent.role}")
            return Action(
                "spared", agent.id,
                detail=f"no demotion target from {agent.role} but "
                       f"{reasons.get(agent.id, 'spared by population dynamics')}",
            )
        rt = self.role_templates[target]
        self.registry.set_role(agent.id, role=rt.role, rank=rt.rank)
        return Action(
            "demote",
            agent.id,
            detail=f"{agent.role}(rank {agent.rank}) → {rt.role}(rank {rt.rank})",
        )

    def _promotion_targets(self, role: str) -> set[str]:
        """Roles one step up the agent's track — the inverse of the demotion map
        (senior_engineer demotes to engineer ⇒ engineer promotes to senior_engineer)."""
        return {up for up, down in self.demotion_map.items() if down == role}

    def _eligible_vacancy_for(self, agent: AgentRecord) -> Vacancy | None:
        """Find the best open vacancy with rank strictly above the agent's.

        Preference order: (1) a vacancy on the agent's own career track (the
        inverse demotion map), (2) the smallest rank jump, (3) oldest vacancy.
        Previously this returned the oldest qualifying vacancy regardless of
        role, so a star engineer could be "promoted" into, say, a CMO slot.
        """
        candidates = [v for v in self.registry.list_vacancies(open_only=True)
                      if v.rank < agent.rank]
        if not candidates:
            return None
        track = self._promotion_targets(agent.role)
        candidates.sort(key=lambda v: (
            0 if v.role in track else 1,
            agent.rank - v.rank,
            v.id,
        ))
        return candidates[0]

    def _do_promote(self, agent: AgentRecord) -> Action:
        v = self._eligible_vacancy_for(agent)
        if v is None:
            return Action("noop", agent.id, detail="top performer; no open higher-rank slot")
        rt = self.role_templates.get(v.role)
        if rt is None:
            return Action("noop", agent.id, detail=f"vacancy {v.id} role missing template")
        # Open a vacancy at the agent's *old* role+manager so the team can be
        # backfilled (a promotion creates a hole below).
        old_vid = self.registry.open_vacancy(
            role=agent.role, rank=agent.rank, manager_id=agent.manager_id,
            reason=f"backfill after {agent.id} promoted",
        )
        self.registry.set_role(agent.id, role=rt.role, rank=rt.rank)
        self.registry.set_manager(agent.id, v.manager_id)
        self.registry.fill_vacancy(v.id, agent.id)
        return Action(
            "promote",
            agent.id,
            detail=f"-> {rt.role}(rank {rt.rank}) under {v.manager_id or 'founder'}; "
                   f"opened backfill vacancy #{old_vid}",
            vacancy_id=v.id,
        )

    # ---------------- public API ----------------

    def apply(self, period: str) -> PromotionResult:
        result = PromotionResult(period=period)
        agents = self.registry.all_active()

        scored: list[tuple[AgentRecord, float | None]] = [
            (a, self._composite(a.id, period)) for a in agents
        ]

        # 1) Fires (and strike accounting).
        prev = self._previous_period(period)
        fire_candidates: list[tuple[AgentRecord, float]] = []
        for a, s in scored:
            if s is None:
                continue
            if s < self.T2_FIRE:
                if prev is not None and self._has_strike(a.id, prev):
                    # Already culled, already spared, or already finalized → skip.
                    if (self._previously_applied(period, a.id, "fire")
                            or self._previously_applied(period, a.id, "spared")):
                        continue
                    fire_candidates.append((a, s))
                else:
                    if self._previously_applied(period, a.id, "strike"):
                        continue
                    self._record_strike(a.id, period)
                    act = Action("strike", a.id, detail=f"composite {s:.3f} < T2", score=s)
                    self._record_applied(period, act)
                    result.actions.append(act)

        # Starvation: agents whose energy balance sank below the threshold are
        # fire candidates too — the economy's cumulative verdict, no second
        # strike needed. They ride the same population guard below.
        starved_detail: dict[str, str] = {}
        if self.economy is not None:
            candidate_ids = {a.id for a, _ in fire_candidates}
            acted = {act.agent_id for act in result.actions}
            by_id = {a.id: (a, s) for a, s in scored}
            try:
                starving = self.economy.starving(threshold=self.starvation_threshold)
            except Exception:  # noqa: BLE001 - economy read must not break selection
                starving = []
            for agent_id, bal in starving:
                if agent_id in candidate_ids or agent_id in acted or agent_id not in by_id:
                    continue
                if (self._previously_applied(period, agent_id, "fire")
                        or self._previously_applied(period, agent_id, "spared")):
                    continue
                a, s = by_id[agent_id]
                fire_candidates.append((a, s if s is not None else 0.0))
                starved_detail[agent_id] = (
                    f"starved: energy balance {bal:,.0f} below "
                    f"{self.starvation_threshold:,.0f}")

        # Run the fire candidates through population dynamics. Without a guard
        # (legacy / unit tests) every candidate is fired. With one, the
        # extinction floor, per-organ niche protection and density-dependent
        # mortality cap decide who is actually removed; the rest are *spared*
        # this period (kept on a strike so they remain first in line next time).
        if fire_candidates:
            allowed, spare_reason = self._filter_fires(fire_candidates)
            for a, s in fire_candidates:
                basis = starved_detail.get(
                    a.id, f"composite {s:.3f} below T2 across two periods")
                if a.id in allowed:
                    act = self._do_fire(a, reason=basis)
                    act.score = s
                    self._record_applied(period, act)
                    result.actions.append(act)
                else:
                    reason = spare_reason.get(
                        a.id, "spared by population dynamics")
                    # Keep the agent on a strike so it stays a fire candidate
                    # next period — selection is deferred, not forgiven.
                    self._record_strike(a.id, period)
                    act = Action("spared", a.id,
                                 detail=f"{basis} but {reason}",
                                 score=s)
                    self._record_applied(period, act)
                    result.actions.append(act)

        # 2) Demotions.
        already = {act.agent_id for act in result.actions}
        for a, s in scored:
            if a.id in already or s is None:
                continue
            if self.T2_FIRE <= s < self.T1_DEMOTE:
                if (self._previously_applied(period, a.id, "demote")
                        or self._previously_applied(period, a.id, "fire")
                        or self._previously_applied(period, a.id, "spared")):
                    continue
                fresh = self.registry.get(a.id)
                if fresh is None or fresh.status != "active":
                    continue
                act = self._do_demote(fresh, period, score=s)
                act.score = s
                self._record_applied(period, act)
                result.actions.append(act)
                already.add(a.id)

        # 3) Promotions, top-down by composite.
        promote_pool = sorted(
            [(a, s) for a, s in scored if s is not None and s >= self.T_PROMOTE and a.id not in already],
            key=lambda x: x[1],
            reverse=True,
        )
        for a, s in promote_pool:
            if self._previously_applied(period, a.id, "promote"):
                continue
            fresh = self.registry.get(a.id)
            if fresh is None or fresh.status != "active":
                continue
            act = self._do_promote(fresh)
            act.score = s
            self._record_applied(period, act)
            result.actions.append(act)

        with connect(self.paths.db_path) as c:
            write_audit(c, event="promotion.apply", actor_id=None,
                        payload={"period": period, "actions": len(result.actions)})
        return result

    # ---------------- hiring / regeneration ----------------

    def fill_open_vacancies(
        self,
        *,
        name_prefix: str = "Hire",
        carryover_enabled: bool = False,
        core_caps: tuple[int, int] | None = None,
        archive_dir: Path | None = None,
        organism=None,
        review_period_turns: int = 50,
    ) -> list[tuple[int, str]]:
        """Hire fresh agents into every currently open vacancy.

        When `carryover_enabled` is True, seed the new agent's core
        memory from the most recent same-role archived predecessor (if any).

        When `organism` (an `ai_organism.organism.Organism`) is provided
        and `organism.config.breed_on_hire` is True, breed a fresh genome
        from the role's elites and assign it to the new hire. If no fresh
        genome was pre-bred for the vacancy in the most recent
        `organism.tick`, we breed one inline. Genesis genomes are seeded
        on first encounter of a role.
        """
        from ..agent.agent import Agent  # local import to avoid cycles

        breed_on_hire = bool(
            organism is not None
            and getattr(getattr(organism, "config", None), "enabled", False)
            and getattr(getattr(organism, "config", None), "breed_on_hire", True)
        )

        filled: list[tuple[int, str]] = []
        for v in self.registry.list_vacancies(open_only=True):
            rt = self.role_templates.get(v.role)
            if rt is None:
                continue
            base = f"{name_prefix}-{v.role}"
            with connect(self.paths.db_path) as c:
                n = c.execute(
                    "SELECT COUNT(*) AS n FROM agents WHERE role=?", (v.role,)
                ).fetchone()["n"]
            name = f"{base}-{n + 1}"
            try:
                rec = self.registry.hire(
                    name=name, role=rt.role, rank=rt.rank, manager_id=v.manager_id
                )
            except ValueError:
                # Manager became inactive between vacancy open and fill; skip.
                continue
            seed = None
            if carryover_enabled:
                seed = _find_predecessor_memory(
                    archive_dir or (self.paths.data_dir / "archive"),
                    db_path=self.paths.db_path,
                    role=rt.role,
                )
                if seed:
                    with connect(self.paths.db_path) as c:
                        write_audit(c, event="memory.carryover", actor_id=None,
                                    payload={"agent_id": rec.id, "role": rt.role,
                                             "chars": len(seed)})
            Agent.hydrate(self.paths, rec, rt, core_caps=core_caps, seed_core_memory=seed)
            self.registry.fill_vacancy(v.id, rec.id)
            # Breed + assign a fresh genome for the hire.
            if breed_on_hire and organism is not None:
                period = _current_period_label(
                    self.paths.db_path,
                    review_period_turns=review_period_turns)
                child = organism.breed_for_role(
                    role=rt.role, period=period,
                    key=f"hire-vac-{v.id}",
                    note=f"hired into vacancy #{v.id}",
                )
                if child is not None:
                    organism.genomes.assign(rec.id, child.id)
            filled.append((v.id, rec.id))
        return filled


def _find_predecessor_memory(archive_dir: Path, *, db_path, role: str) -> str | None:
    """Return the compacted core_memory.md of the most recently fired agent in `role`.

    Reads from `data/archive/<id>/core_memory.md` after correlating role from
    the `agents` table.
    """
    if not archive_dir.exists():
        return None
    with connect(db_path) as c:
        rows = c.execute(
            "SELECT id FROM agents WHERE role=? AND status='fired' "
            "ORDER BY fire_date DESC LIMIT 5",
            (role,),
        ).fetchall()
    for r in rows:
        candidate = archive_dir / r["id"] / "core_memory.md"
        if candidate.exists():
            try:
                return candidate.read_text(encoding="utf-8")
            except OSError:
                continue
    return None


def _current_period_label(db_path: Path, *, review_period_turns: int = 50) -> str:
    """Best-effort period label derived from total turns, mirroring
    Runtime._derive_period. Used by ``fill_open_vacancies`` when no
    explicit period is in scope.
    """
    with connect(db_path) as c:
        row = c.execute("SELECT COUNT(*) AS n FROM turns").fetchone()
    n = int(row["n"]) if row else 0
    return f"P{1 + (n // max(1, int(review_period_turns))):04d}"


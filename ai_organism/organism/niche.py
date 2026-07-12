"""Niche dynamics — species grow into demand and go extinct when it vanishes.

Population dynamics (``population.py``) governs *deaths* — selection under a
carrying capacity. This is the symmetric half: **births and extinctions driven
by ecological niches.**

A role is a species occupying a niche. Faithful evolution says:

* **Growth into an open niche.** When a role's work is piling up faster than its
  cells can close it — an under-served niche — and the ecosystem has energy
  headroom (population below carrying capacity), the species *grows*: a vacancy
  opens and a fresh, bred cell fills it. This is the logistic-growth half — the
  population expands toward `K` only where there is demand and room.
* **Extinction of an empty niche.** When a role's niche collapses — no backlog,
  no throughput, no activity over a window — keeping idle cells just burns
  energy. The species is retired (its cells reorged out, no backfill), freeing
  capacity for niches that have demand. The floor is respected: niche dynamics
  never drives total population below the minimum viable size.

Pure read for ``assess``/``propose``; ``apply`` mutates the org and is
idempotent per ``(period, kind, role)`` via ``evolution_events``. Opt-in via
``CompanyConfig.speciation_enabled`` (default off), like org evolution.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..db import connect
from ..util import now_iso, write_audit

# Look-back for "is this niche still active?" (throughput / turns).
_DEFAULT_IDLE_WINDOW_MINUTES = 24 * 60


@dataclass(frozen=True)
class NichePolicy:
    enabled: bool = False
    # Grow when a role's backlog per cell is at least this (under-served niche).
    backlog_per_agent_grow: float = 3.0
    # ...and there is at least this much absolute backlog (avoid tiny-N noise).
    min_backlog_grow: int = 3
    # A niche is "collapsed" if it has had no activity for this long.
    idle_window_minutes: int = _DEFAULT_IDLE_WINDOW_MINUTES
    # Only retire a role that still has at least this many (idle) cells.
    collapse_min_agents: int = 1
    # Gate growth on carrying capacity when a PopulationDynamics is supplied.
    respect_capacity: bool = True


@dataclass
class NicheReading:
    role: str
    agents: int
    backlog: int              # open + in_progress tasks owned by the role
    closed_recent: int        # tasks closed in the window
    turns_recent: int         # turns taken in the window
    backlog_per_agent: float
    verdict: str              # 'grow' | 'steady' | 'collapse'

    def to_dict(self) -> dict:
        return {
            "role": self.role, "agents": self.agents, "backlog": self.backlog,
            "closed_recent": self.closed_recent, "turns_recent": self.turns_recent,
            "backlog_per_agent": round(self.backlog_per_agent, 2),
            "verdict": self.verdict,
        }


@dataclass
class NicheAction:
    kind: str                 # 'grow_role' | 'retire_role'
    role: str
    detail: str = ""
    vacancy_id: int | None = None
    fired: list[str] = field(default_factory=list)


class NicheDynamics:
    def __init__(self, *, paths, registry, policy: NichePolicy, population=None) -> None:
        self.paths = paths
        self.registry = registry
        self.policy = policy
        self.population = population

    # ------------------------------------------------------------------ read
    def assess(self, *, now: datetime | None = None) -> list[NicheReading]:
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        cutoff = (now - timedelta(minutes=self.policy.idle_window_minutes)).isoformat(
            timespec="microseconds"
        )
        readings: list[NicheReading] = []
        with connect(self.paths.db_path) as c:
            roles = [r["role"] for r in c.execute(
                "SELECT DISTINCT role FROM agents WHERE status='active' ORDER BY role"
            ).fetchall()]
            for role in roles:
                agents = c.execute(
                    "SELECT COUNT(*) n FROM agents WHERE status='active' AND role=?",
                    (role,),
                ).fetchone()["n"]
                backlog = c.execute(
                    "SELECT COUNT(*) n FROM tasks t JOIN agents a ON a.id=t.owner_id "
                    "WHERE a.role=? AND a.status='active' "
                    "AND t.status IN ('open','in_progress')",
                    (role,),
                ).fetchone()["n"]
                closed_recent = c.execute(
                    "SELECT COUNT(*) n FROM tasks t JOIN agents a ON a.id=t.owner_id "
                    "WHERE a.role=? AND t.status='done' AND t.updated_ts >= ?",
                    (role, cutoff),
                ).fetchone()["n"]
                turns_recent = c.execute(
                    "SELECT COUNT(*) n FROM turns tn JOIN agents a ON a.id=tn.agent_id "
                    "WHERE a.role=? AND tn.ts >= ?",
                    (role, cutoff),
                ).fetchone()["n"]
                bpa = backlog / max(1, agents)
                if (backlog >= self.policy.min_backlog_grow
                        and bpa >= self.policy.backlog_per_agent_grow):
                    verdict = "grow"
                elif (agents >= self.policy.collapse_min_agents
                      and backlog == 0 and closed_recent == 0 and turns_recent == 0):
                    verdict = "collapse"
                else:
                    verdict = "steady"
                readings.append(NicheReading(
                    role=role, agents=agents, backlog=backlog,
                    closed_recent=closed_recent, turns_recent=turns_recent,
                    backlog_per_agent=bpa, verdict=verdict,
                ))
        return readings

    # --------------------------------------------------------------- propose
    def propose(self, period: str, *, now: datetime | None = None) -> list[NicheAction]:
        if not self.policy.enabled:
            return []
        readings = self.assess(now=now)
        # Carrying-capacity headroom for growth (births gated by K).
        capacity: int | None = None
        floor = 0
        if self.population is not None:
            st = self.population.snapshot()
            floor = st.floor
            if self.policy.respect_capacity:
                capacity = st.capacity
        size = sum(r.agents for r in readings)

        actions: list[NicheAction] = []
        # Growth: in-demand niches, worst-backlog first, while there's room.
        # Each birth consumes headroom — re-check against K per action so a
        # period with several under-served niches can't overshoot capacity.
        # (Tracked separately from `size`: proposed births are vacancies, not
        # yet living cells, so they must not loosen the extinction-floor
        # check for retirements below.)
        projected = size
        for r in sorted([x for x in readings if x.verdict == "grow"],
                        key=lambda x: -x.backlog_per_agent):
            if capacity is not None and projected >= capacity:
                break
            actions.append(NicheAction(
                kind="grow_role", role=r.role,
                detail=f"backlog {r.backlog} over {r.agents} cell(s) "
                       f"({r.backlog_per_agent:.1f}/cell) — under-served niche",
            ))
            projected += 1
        # Extinction: collapsed niches, but never below the population floor.
        for r in sorted([x for x in readings if x.verdict == "collapse"],
                        key=lambda x: x.agents):
            if size - r.agents < floor:
                continue
            actions.append(NicheAction(
                kind="retire_role", role=r.role,
                detail=f"{r.agents} idle cell(s), no backlog/throughput/turns "
                       f"in window — niche collapsed",
            ))
            size -= r.agents
        return actions

    # ----------------------------------------------------------------- apply
    def _previously_applied(self, period: str, kind: str, role: str) -> bool:
        with connect(self.paths.db_path) as c:
            return c.execute(
                "SELECT 1 FROM evolution_events "
                "WHERE period=? AND kind=? AND target_id=? LIMIT 1",
                (period, kind, role),
            ).fetchone() is not None

    def _record(self, period: str, action: NicheAction) -> None:
        with connect(self.paths.db_path) as c:
            c.execute(
                "INSERT OR IGNORE INTO evolution_events "
                "(period, kind, target_id, ts, detail) VALUES (?, ?, ?, ?, ?)",
                (period, action.kind, action.role, now_iso(), action.detail),
            )
            write_audit(c, event="speciation.applied", actor_id=None,
                        payload={"period": period, "kind": action.kind,
                                 "role": action.role, "detail": action.detail,
                                 "vacancy_id": action.vacancy_id,
                                 "fired": action.fired})

    def _role_anchor(self, role: str) -> tuple[int, str | None] | None:
        """Pick (rank, manager_id) for a new cell of `role` from an existing one."""
        for a in self.registry.all_active():
            if a.role == role:
                return (a.rank, a.manager_id)
        return None

    def apply(self, period: str, actions: list[NicheAction] | None = None,
              *, now: datetime | None = None) -> list[NicheAction]:
        if not self.policy.enabled:
            return []
        actions = actions if actions is not None else self.propose(period, now=now)
        applied: list[NicheAction] = []
        for a in actions:
            if self._previously_applied(period, a.kind, a.role):
                continue
            if a.kind == "grow_role":
                anchor = self._role_anchor(a.role)
                if anchor is None:
                    continue
                rank, mgr = anchor
                a.vacancy_id = self.registry.open_vacancy(
                    role=a.role, rank=rank, manager_id=mgr,
                    reason=f"grow niche: {a.detail}",
                )
                self._record(period, a)
                applied.append(a)
            elif a.kind == "retire_role":
                fired: list[str] = []
                for ag_id in [x.id for x in self.registry.all_active()
                              if x.role == a.role]:
                    # Re-fetch: an earlier fire in this loop may have
                    # re-parented this agent (same-role manager chains), and a
                    # stale snapshot would reassign its reports to an
                    # already-fired manager.
                    ag = self.registry.get(ag_id)
                    if ag is None or ag.status != "active":
                        continue
                    self.registry.reassign_reports(ag.id, ag.manager_id)
                    self.registry.fire(ag.id, reason=f"niche retired: {a.detail}")
                    fired.append(ag.id)
                a.fired = fired
                self._record(period, a)
                applied.append(a)
        return applied

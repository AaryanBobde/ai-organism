"""Population dynamics — natural selection that can't drive itself extinct.

Truncation-firing on a fixed threshold is *not* faithful to evolution: a bad
stretch (a model outage, a hard directive) drags everyone below the line and the
whole company is culled at once. Real selection operates inside an ecosystem:

* **Carrying capacity (K).** The environment's energy — here the daily token
  budget — can only sustain so many cells. Population self-regulates toward K.
* **Density-dependent mortality.** Selection *intensity* tracks crowding. When
  the org is at/over capacity, competition for energy is fierce and the weak are
  culled hard; when there's headroom, mortality relaxes and even underperformers
  survive (and the org grows into its niches). This is the logistic / r–K story
  from ecology, applied to an AI company.
* **Minimum viable population (the extinction floor).** Below a floor a species
  goes extinct; we never fire beneath it.
* **Niche / organ protection.** The last cell of an organ (role) is never fired —
  losing the last of a kind collapses a capability the org can't trivially regrow.

This module decides *which* of the promotion engine's fire candidates may
actually be removed in a period. Everything here is a pure read over SQLite plus
the policy; it mutates nothing. The engine stays a dumb primitive (legacy, no
guard) unless a :class:`PopulationDynamics` is handed to it — so unit tests of
raw selection are unaffected while real companies run inside the ecosystem.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from ..db import connect

# Look-back for estimating per-capita energy use (mean tokens / agent / day).
_PER_CAPITA_WINDOW_DAYS = 7


@dataclass(frozen=True)
class PopulationPolicy:
    """Ecosystem rules. Defaults are production-sane; the engine only enforces
    them when a policy with ``enabled=True`` is supplied."""

    enabled: bool = False
    # Hard extinction floor: never fire below this many active cells.
    min_population: int = 3
    # Never fire the last `min_per_organ` cells of any single role (niche).
    min_per_organ: int = 1
    # Density-dependent mortality cap, as a fraction of the population, at full
    # crowding (pressure >= 1) and at zero crowding respectively.
    max_cull_fraction: float = 0.34
    min_cull_fraction: float = 0.0
    # Per-capita daily token cost used to derive carrying capacity from the
    # budget. 0 = estimate it from recent turns.
    per_capita_daily_tokens: int = 0
    # Only fire when the niche can be regenerated from fitter breeding stock.
    # Off by default: leaving a dying org stuck with bad agents is also a failure
    # mode, and the floor/cap already prevent extinction.
    require_regeneration: bool = False
    # Permit firing the last cell of an organ when the firing flow backfills
    # the niche (the promotion engine opens a vacancy on every fire and the
    # cycle re-hires a freshly bred cell). Without this, an org with one cell
    # per role — like the default 8-agent seed — can never fire anyone, so
    # selection pressure silently stops existing. The extinction floor and
    # mortality budget still apply. Off by default in the raw policy (legacy);
    # PopulationDynamicsConfig turns it on for real companies.
    allow_backfilled_niche_fire: bool = False


@dataclass
class FireCandidate:
    agent_id: str
    role: str
    score: float | None
    # Best fitness breedable for this role (elite/genome), if known. Used only
    # when policy.require_regeneration is on.
    replacement_fitness: float | None = None


@dataclass
class PopulationState:
    size: int                       # active cells
    by_organ: dict[str, int]        # role -> active count
    capacity: int | None            # K (None = unbounded / unknown)
    floor: int                      # minimum viable population
    pressure: float                 # size / K (1.0 when K unknown)
    cull_fraction: float            # density-derived mortality fraction this period
    mortality_budget: int           # max fires permitted this period

    def to_dict(self) -> dict:
        return {
            "size": self.size,
            "organs": len(self.by_organ),
            "by_organ": dict(self.by_organ),
            "capacity": self.capacity,
            "floor": self.floor,
            "pressure": round(self.pressure, 3),
            "cull_fraction": round(self.cull_fraction, 3),
            "mortality_budget": self.mortality_budget,
        }


@dataclass
class FireVerdict:
    agent_id: str
    permitted: bool
    reason: str


@dataclass
class PermitResult:
    permitted: list[str]
    denied: list[FireVerdict] = field(default_factory=list)
    state: PopulationState | None = None


def estimate_per_capita_daily_tokens(
    db_path: Path | str, *, now: datetime | None = None
) -> int:
    """Mean tokens burned per active-agent-day over the recent window.

    Returns 0 when there isn't enough history to estimate (caller then treats
    carrying capacity as unknown rather than inventing a number).
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    cutoff = (now - timedelta(days=_PER_CAPITA_WINDOW_DAYS)).isoformat(
        timespec="microseconds"
    )
    with connect(Path(db_path)) as c:
        row = c.execute(
            "SELECT COALESCE(SUM(prompt_tokens + output_tokens), 0) AS toks, "
            "       COUNT(DISTINCT agent_id || substr(ts, 1, 10)) AS agent_days "
            "FROM turns WHERE ts >= ?",
            (cutoff,),
        ).fetchone()
    toks = int(row["toks"] or 0)
    agent_days = int(row["agent_days"] or 0)
    if agent_days <= 0 or toks <= 0:
        return 0
    return max(1, toks // agent_days)


def carrying_capacity(daily_budget: int, per_capita_daily_tokens: int) -> int | None:
    """K = how many cells the daily energy budget can sustain. None = unbounded
    (no budget) or unknown (no per-capita estimate)."""
    if daily_budget <= 0 or per_capita_daily_tokens <= 0:
        return None
    return max(1, int(daily_budget // per_capita_daily_tokens))


class PopulationDynamics:
    """Decides which fire candidates a period may actually remove."""

    def __init__(
        self,
        db_path: Path | str,
        policy: PopulationPolicy,
        *,
        daily_budget: int = 0,
        now: datetime | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.policy = policy
        self.daily_budget = max(0, int(daily_budget))
        self._now = now

    # ---- census ----

    def _census(self) -> tuple[int, dict[str, int]]:
        with connect(self.db_path) as c:
            rows = c.execute(
                "SELECT role, COUNT(*) AS n FROM agents "
                "WHERE status='active' GROUP BY role"
            ).fetchall()
        by_organ = {r["role"]: int(r["n"]) for r in rows}
        size = sum(by_organ.values())
        return size, by_organ

    def carrying_capacity(self) -> int | None:
        per_capita = self.policy.per_capita_daily_tokens
        if per_capita <= 0:
            per_capita = estimate_per_capita_daily_tokens(self.db_path, now=self._now)
        return carrying_capacity(self.daily_budget, per_capita)

    def snapshot(self) -> PopulationState:
        size, by_organ = self._census()
        cap = self.carrying_capacity()
        # No known capacity → treat as fully crowded so the mortality *cap* still
        # bounds culling (we just can't relax it without an energy signal).
        pressure = 1.0 if (cap is None or cap <= 0) else size / cap
        p = max(0.0, min(1.0, pressure))
        lo = max(0.0, min(1.0, float(self.policy.min_cull_fraction)))
        hi = max(lo, min(1.0, float(self.policy.max_cull_fraction)))
        cull_fraction = lo + (hi - lo) * p
        mortality_budget = int(size * cull_fraction)
        return PopulationState(
            size=size,
            by_organ=by_organ,
            capacity=cap,
            floor=max(0, int(self.policy.min_population)),
            pressure=pressure,
            cull_fraction=cull_fraction,
            mortality_budget=mortality_budget,
        )

    # ---- the decision ----

    def _can_regenerate(self, cand: FireCandidate) -> bool:
        if cand.replacement_fitness is None:
            # No information either way → don't block the cull on this account.
            return True
        return cand.replacement_fitness > (cand.score or 0.0)

    def permit_fires(self, candidates: Iterable[FireCandidate]) -> PermitResult:
        """Approve fires worst-first, honoring floor, organ and density caps.

        Worst performers are considered first so that when the mortality budget
        binds, the *least* fit are the ones removed — selection, not lottery.
        """
        state = self.snapshot()
        if not self.policy.enabled:
            # Guard inert → legacy behavior: everyone proposed is permitted.
            return PermitResult([c.agent_id for c in candidates], [], state)

        ordered = sorted(
            candidates,
            key=lambda c: (c.score if c.score is not None else float("inf")),
        )
        size = state.size
        organ = dict(state.by_organ)
        budget = state.mortality_budget
        permitted: list[str] = []
        denied: list[FireVerdict] = []
        for c in ordered:
            if budget <= 0:
                denied.append(FireVerdict(
                    c.agent_id, False,
                    "density-dependent mortality cap reached for this period",
                ))
                continue
            if size - 1 < state.floor:
                denied.append(FireVerdict(
                    c.agent_id, False,
                    f"would breach minimum viable population (floor {state.floor})",
                ))
                continue
            if (organ.get(c.role, 0) - 1 < self.policy.min_per_organ
                    and not self.policy.allow_backfilled_niche_fire):
                denied.append(FireVerdict(
                    c.agent_id, False,
                    f"last surviving '{c.role}' — preserving the niche",
                ))
                continue
            if self.policy.require_regeneration and not self._can_regenerate(c):
                denied.append(FireVerdict(
                    c.agent_id, False,
                    "no fitter breeding stock to regenerate the niche",
                ))
                continue
            permitted.append(c.agent_id)
            size -= 1
            organ[c.role] = organ.get(c.role, 0) - 1
            budget -= 1
        return PermitResult(permitted, denied, state)

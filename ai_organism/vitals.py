"""Vital signs — read the organism's pulse, metabolism, and health.

AI Organism is a *living* company: a population of agents that work, get
reviewed, breed new genomes, and die off. This module reads the same SQLite
state every other subsystem writes and renders it as the kind of signals you'd
read off a living thing — a heartbeat, an energy burn rate, an overall vitality,
a sense of how far it has evolved.

Nothing here mutates state. ``compute_vitals(db_path)`` is a pure read over the
database plus the wall clock, so it's cheap to poll (the dashboard refreshes it
every few seconds) and trivial to unit-test against a hand-built DB.

The composite **vitality** score (0–100) is a weighted blend of four sub-scores,
each itself 0–100 and exposed in ``Vitals.components`` for transparency:

* **throughput**   — how much work the organism actually closes vs. leaves open.
* **stability**    — roster health: active vs. fired, dampened by escalation load.
* **responsiveness** — is it *doing* anything right now (recent turns, not paused).
* **sustainability** — is it living within its energy (token) budget.

Everything degrades gracefully on an empty/young database: a freshly seeded
company reads as ``awakening`` rather than ``dead``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .db import connect

# How far back the "rate" signals (pulse, metabolism) look. Short enough to feel
# live, long enough that a single slow turn doesn't read as flatline.
DEFAULT_WINDOW_MINUTES = 10

# How far back to count *open escalation pressure*. Escalations have no explicit
# "resolved" state, so an all-time count would make stress/stability decay
# monotonically for the life of the company — a long-lived org would read
# `feverish` forever even after every escalation was long since handled. Bound
# the pressure to a recent window so it reflects *current* load and ages out.
ESCALATION_WINDOW_MINUTES = 24 * 60


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------

@dataclass
class Vitals:
    """A point-in-time reading of the organism's vital signs."""

    # ---- liveness / identity ----
    state: str                      # dormant|awakening|thriving|steady|strained|feverish|resting
    alive: bool                     # has a heartbeat in the recent window
    last_heartbeat: str | None      # ISO ts of the most recent turn (the last "beat")

    # ---- the headline number ----
    vitality: int                   # 0..100 composite health

    # ---- rates over the recent window ----
    pulse_bpm: float                # turns per minute (the heartbeat)
    metabolism_tpm: float           # tokens per minute (energy burn)

    # ---- anatomy ----
    cells: int                      # active agents
    organs: int                     # distinct active roles
    generation: int                 # deepest genome generation reached (evolution)
    adaptation: float | None        # mean latest composite KPI of active agents, 0..1 (or None)

    # ---- load / stress ----
    stress: int                     # 0..100 (escalations, approvals, over-budget)
    open_tasks: int
    escalations: int
    approvals_pending: int

    # ---- ground truth ----
    verified_done: int              # done tasks that passed a machine verifier
    verification: int | None        # % of done tasks machine-verified (None if no done tasks)

    # ---- energy budget ----
    tokens_today: int
    token_budget: int               # 0 == no budget configured
    budget_pct: int                 # 0..100 of today's budget consumed

    # ---- transparency / context ----
    components: dict[str, int] = field(default_factory=dict)
    window_minutes: int = DEFAULT_WINDOW_MINUTES
    notes: list[str] = field(default_factory=list)

    # Human-readable, one-word mood for the state (used by UIs).
    STATE_LABELS = {
        "dormant": "Dormant",
        "awakening": "Awakening",
        "thriving": "Thriving",
        "steady": "Steady",
        "strained": "Strained",
        "feverish": "Feverish",
        "resting": "Resting",
    }

    @property
    def state_label(self) -> str:
        return self.STATE_LABELS.get(self.state, self.state.title())

    @property
    def pulse_descriptor(self) -> str:
        if self.pulse_bpm <= 0:
            return "flatline"
        if self.pulse_bpm < 0.5:
            return "resting"
        if self.pulse_bpm < 2:
            return "active"
        return "racing"

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "state_label": self.state_label,
            "alive": self.alive,
            "last_heartbeat": self.last_heartbeat,
            "vitality": self.vitality,
            "pulse_bpm": round(self.pulse_bpm, 2),
            "pulse_descriptor": self.pulse_descriptor,
            "metabolism_tpm": round(self.metabolism_tpm, 1),
            "cells": self.cells,
            "organs": self.organs,
            "generation": self.generation,
            "adaptation": (None if self.adaptation is None
                           else round(self.adaptation, 3)),
            "stress": self.stress,
            "open_tasks": self.open_tasks,
            "escalations": self.escalations,
            "approvals_pending": self.approvals_pending,
            "verified_done": self.verified_done,
            "verification": self.verification,
            "tokens_today": self.tokens_today,
            "token_budget": self.token_budget,
            "budget_pct": self.budget_pct,
            "components": dict(self.components),
            "window_minutes": self.window_minutes,
            "notes": list(self.notes),
        }


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _clamp(x: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, x))


def _scalar(c, sql: str, params: tuple = ()) -> Any:
    row = c.execute(sql, params).fetchone()
    if row is None:
        return None
    return row[0]


def _count(c, sql: str, params: tuple = ()) -> int:
    return int(_scalar(c, sql, params) or 0)


# ---------------------------------------------------------------------------
# Computation
# ---------------------------------------------------------------------------

def compute_vitals(
    db_path: Path | str,
    *,
    token_budget: int = 0,
    now: datetime | None = None,
    window_minutes: int = DEFAULT_WINDOW_MINUTES,
    paused: bool | None = None,
    shutdown: bool | None = None,
) -> Vitals:
    """Read the database and return a :class:`Vitals` snapshot.

    Args:
        db_path: path to the company SQLite database.
        token_budget: daily global token budget (0 = unbounded). Usually passed
            from ``CompanyConfig.tokens_per_day_global``.
        now: override the clock (tests). Defaults to ``datetime.now(utc)``.
        window_minutes: look-back window for pulse/metabolism rates.
        paused / shutdown: control-plane flags. If left ``None`` they are read
            from :class:`~ai_organism.control.ControlState`.
    """
    db_path = Path(db_path)
    now = now or datetime.now(timezone.utc)
    # Timestamps in the DB are tz-aware UTC (util.now_iso); a naive `now` would
    # produce an offset-less cutoff that mis-sorts against them. Coerce to UTC.
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    window_minutes = max(1, int(window_minutes))
    cutoff = (now - timedelta(minutes=window_minutes)).isoformat(timespec="microseconds")
    today = now.strftime("%Y-%m-%d")

    if paused is None or shutdown is None:
        from .control import ControlState
        ctrl = ControlState(db_path)
        if paused is None:
            paused = ctrl.is_paused()
        if shutdown is None:
            shutdown = ctrl.is_shutdown_requested()

    notes: list[str] = []

    with connect(db_path) as c:
        cells = _count(c, "SELECT COUNT(*) FROM agents WHERE status='active'")
        organs = _count(
            c, "SELECT COUNT(DISTINCT role) FROM agents WHERE status='active'"
        )
        # Unhealed wounds: vacancies the organism opened (e.g. on a performance
        # fire) but has not yet regenerated by breeding/hiring a replacement.
        open_vacancies = _count(
            c,
            "SELECT COUNT(*) FROM vacancies "
            "WHERE filled_by IS NULL AND filled_ts IS NULL",
        )

        total_turns = _count(c, "SELECT COUNT(*) FROM turns")
        last_heartbeat = _scalar(c, "SELECT ts FROM turns ORDER BY id DESC LIMIT 1")
        recent_turns = _count(
            c, "SELECT COUNT(*) FROM turns WHERE ts >= ?", (cutoff,)
        )
        recent_tokens = _count(
            c,
            "SELECT COALESCE(SUM(prompt_tokens + output_tokens), 0) "
            "FROM turns WHERE ts >= ?",
            (cutoff,),
        )
        tokens_today = _count(
            c,
            "SELECT COALESCE(SUM(prompt_tokens + output_tokens), 0) "
            "FROM turns WHERE substr(ts, 1, 10) = ?",
            (today,),
        )

        done = _count(c, "SELECT COUNT(*) FROM tasks WHERE status='done'")
        abandoned = _count(c, "SELECT COUNT(*) FROM tasks WHERE status='abandoned'")
        open_tasks = _count(
            c, "SELECT COUNT(*) FROM tasks WHERE status IN ('open','in_progress')"
        )
        # Ground truth: how much of what the org claims as "done" a machine
        # verifier actually confirmed. This is the quality of the fitness
        # signal every selection/breeding decision downstream depends on.
        from .tasks.verify import AUTO_EVALUATOR
        verified_done = _count(
            c,
            "SELECT COUNT(*) FROM tasks WHERE status='done' AND evaluator_id=?",
            (AUTO_EVALUATOR,),
        )

        # Recent escalation pressure only (see ESCALATION_WINDOW_MINUTES): an
        # all-time count would permanently depress vitality once a handful of
        # escalations had ever been raised.
        esc_cutoff = (
            now - timedelta(minutes=ESCALATION_WINDOW_MINUTES)
        ).isoformat(timespec="microseconds")
        escalations = _count(
            c,
            "SELECT COUNT(*) FROM messages "
            "WHERE recipient_id IS NULL AND kind='escalation' AND ts >= ?",
            (esc_cutoff,),
        )
        try:
            approvals_pending = _count(
                c, "SELECT COUNT(*) FROM tool_approvals WHERE status='pending'"
            )
        except Exception:
            approvals_pending = 0

        generation = _count(c, "SELECT COALESCE(MAX(generation), 0) FROM genomes")
        # Adaptation = mean of each active agent's most-recent finalized composite
        # KPI (0..1). This is the same signal that drives elite selection for
        # breeding (reviews.scoring) — and unlike the vestigial genomes.fitness
        # column, it actually gets written during normal operation.
        adaptation = _scalar(
            c,
            "SELECT AVG(latest.value) FROM ("
            "  SELECT k.value FROM kpis k"
            "  JOIN agents a ON a.id = k.agent_id"
            "  WHERE k.metric='composite' AND a.status='active'"
            "    AND k.period = ("
            "      SELECT MAX(k2.period) FROM kpis k2"
            "      WHERE k2.agent_id = k.agent_id AND k2.metric='composite'"
            "    )"
            ") latest",
        )
        adaptation = None if adaptation is None else float(adaptation)

    # ---- rates ----
    pulse_bpm = recent_turns / window_minutes
    metabolism_tpm = recent_tokens / window_minutes

    # ---- energy budget ----
    token_budget = max(0, int(token_budget))
    budget_pct = (
        int(_clamp(round(100 * tokens_today / token_budget))) if token_budget else 0
    )

    # ---- vitality sub-scores (each 0..100) ----
    total_tasks = done + abandoned + open_tasks
    if total_tasks == 0:
        throughput = 50.0  # nothing to judge yet
    else:
        throughput = _clamp(100 * done / total_tasks)

    # Stability = homeostasis, not headcount permanence. Firing an
    # underperformer is apoptosis — healthy renewal — so it is NOT penalized
    # (the old all-time `fired/(active+fired)` ratio drove vitality down for the
    # life of any company that actually evolved). What erodes stability is
    # *unhealed wounds*: vacancies opened but not yet refilled, relative to body
    # size. Fire-then-breed restores stability; losses the org can't regenerate
    # do not.
    if cells == 0:
        stability = 50.0  # nothing alive to assess
    else:
        wound_ratio = open_vacancies / (cells + open_vacancies)
        stability = _clamp(100 * (1 - wound_ratio))
    stability = _clamp(stability - min(40, escalations * 8))

    if shutdown:
        responsiveness = 0.0
    elif paused:
        responsiveness = 20.0
    elif recent_turns == 0:
        responsiveness = 50.0 if total_turns == 0 else 25.0
    else:
        responsiveness = _clamp(40 + recent_turns * 10)

    if not token_budget:
        sustainability = 80.0
    elif budget_pct < 50:
        sustainability = 100.0
    else:
        sustainability = _clamp(100 - (budget_pct - 50) * 1.4, lo=20)

    components = {
        "throughput": int(round(throughput)),
        "stability": int(round(stability)),
        "responsiveness": int(round(responsiveness)),
        "sustainability": int(round(sustainability)),
    }
    vitality = int(round(
        0.35 * throughput
        + 0.25 * stability
        + 0.25 * responsiveness
        + 0.15 * sustainability
    ))

    # ---- stress / temperature ----
    stress = int(_clamp(
        escalations * 12
        + approvals_pending * 8
        + max(0, budget_pct - 80)
        + (40 if shutdown else 0)
    ))

    alive = recent_turns > 0

    # ---- organism state machine ----
    # Precedence: existence → acute distress (shutdown / high stress) → life stage.
    # A requested shutdown or a stress spike is salient even before the first run.
    if cells == 0:
        state = "dormant"
        notes.append("No active agents — seed a company to bring it to life.")
    elif shutdown:
        state = "feverish"
        notes.append("Shutdown requested.")
    elif stress >= 60:
        state = "feverish"
    elif total_turns == 0:
        state = "awakening"
        notes.append("Seeded but never run — start the worker to begin its life.")
    elif not alive and not paused:
        state = "resting"
    elif vitality >= 75:
        state = "thriving"
    elif vitality >= 50:
        state = "steady"
    else:
        state = "strained"

    if paused and cells > 0:
        notes.append("Scheduler is paused.")

    return Vitals(
        state=state,
        alive=alive,
        last_heartbeat=last_heartbeat,
        vitality=vitality,
        pulse_bpm=pulse_bpm,
        metabolism_tpm=metabolism_tpm,
        cells=cells,
        organs=organs,
        generation=generation,
        adaptation=adaptation,
        stress=stress,
        open_tasks=open_tasks,
        escalations=escalations,
        approvals_pending=approvals_pending,
        verified_done=verified_done,
        verification=(None if done == 0
                      else int(round(100 * verified_done / done))),
        tokens_today=tokens_today,
        token_budget=token_budget,
        budget_pct=budget_pct,
        components=components,
        window_minutes=window_minutes,
        notes=notes,
    )


# ---------------------------------------------------------------------------
# Time series (the heartbeat trace)
# ---------------------------------------------------------------------------

# Keep the trace bounded; at one snapshot per ~30s this is many hours of history.
_SNAPSHOT_RETENTION = 5000


def record_snapshot(
    db_path: Path | str,
    *,
    token_budget: int = 0,
    now: datetime | None = None,
    min_interval_s: float = 30.0,
) -> Vitals | None:
    """Append a vital-signs snapshot — throttled so callers can fire freely.

    Returns the :class:`Vitals` that was recorded, or ``None`` if the most
    recent snapshot is newer than ``min_interval_s`` (nothing written). Safe to
    call from the scheduler's hot loop: it self-throttles and prunes old rows.
    """
    db_path = Path(db_path)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    with connect(db_path) as c:
        last = _scalar(c, "SELECT ts FROM vitals_snapshots ORDER BY id DESC LIMIT 1")
    if last and min_interval_s > 0:
        try:
            last_dt = datetime.fromisoformat(last)
            if (now - last_dt).total_seconds() < min_interval_s:
                return None
        except ValueError:
            pass

    v = compute_vitals(db_path, token_budget=token_budget, now=now)
    with connect(db_path) as c:
        c.execute(
            "INSERT INTO vitals_snapshots "
            "(ts, state, vitality, pulse_bpm, metabolism_tpm, stress, generation) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (now.isoformat(timespec="microseconds"), v.state, v.vitality,
             round(v.pulse_bpm, 4), round(v.metabolism_tpm, 4), v.stress, v.generation),
        )
        # Opportunistic prune: keep only the most recent rows.
        c.execute(
            "DELETE FROM vitals_snapshots WHERE id <= "
            "(SELECT MAX(id) FROM vitals_snapshots) - ?",
            (_SNAPSHOT_RETENTION,),
        )
    return v


def vitals_series(
    db_path: Path | str, *, limit: int = 60
) -> list[dict[str, Any]]:
    """Return the last ``limit`` snapshots, oldest→newest, for the sparkline."""
    limit = max(2, min(2000, int(limit)))
    with connect(db_path) as c:
        rows = c.execute(
            "SELECT ts, state, vitality, pulse_bpm, metabolism_tpm, stress, generation "
            "FROM vitals_snapshots ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    out = [
        {
            "ts": r["ts"], "state": r["state"], "vitality": int(r["vitality"]),
            "pulse_bpm": float(r["pulse_bpm"]), "metabolism_tpm": float(r["metabolism_tpm"]),
            "stress": int(r["stress"]), "generation": int(r["generation"]),
        }
        for r in rows
    ]
    out.reverse()  # oldest first
    return out

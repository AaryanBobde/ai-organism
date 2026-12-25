"""Single-worker priority scheduler.

Priority = w1*urgency + w2*rank_inverse + w3*staleness + w4*founder_pinned

Terms are commensurate: urgency = unread-message count, rank_inverse is 0..1,
staleness is an ordinal 0..1 rank of idleness within the eligible cohort
(most idle / never-run = 1), pinned is 0/1. With the default weights an unread
Founder directive outweighs any amount of idleness, while the most-idle agent
still wins among equals — fair at any turn cadence.

The org table IS the queue. Each tick we score every active agent and pop the best.
This makes the system fully restart-safe.

Hardening:
  * Urgency uses ``last_seen_message_id`` (the inbox cursor) — not
    ``last_turn_ts`` — so an agent that ran without reading mail is still
    correctly flagged as having unread.
  * Per-agent backoff (``next_eligible_ts``): when a turn fails repeatedly
    we delay re-scheduling so a broken agent doesn't starve the org.
  * ``run()`` no longer aborts the whole batch on a single None tick.
  * On init we sweep the cross-process gateway_lock if its holder pid is
    no longer alive — recovers from SIGKILL of a peer process.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

from ..agent.agent import Agent
from ..agent.recovery import _pid_alive, sweep_crashed_turns
from ..agent.runtime import Runtime
from ..config import RoleTemplate
from ..control import ControlState
from ..db import connect
from ..org import OrgRegistry
from ..storage.paths import Paths
from ..util import write_audit


@dataclass
class Weights:
    urgency: float = 1.0
    rank_inverse: float = 0.5
    staleness: float = 0.8
    pinned: float = 5.0


# Per-tick sleep when paused or polling for the next eligible agent. Bounded
# so shutdown / pause stay responsive.
_IDLE_SLEEP_S = 0.05
# Upper bound on a single idle sleep so shutdown is honoured promptly even when
# the soonest backoff window is far off.
_MAX_IDLE_SLEEP_S = 5.0


def _sweep_stale_gateway_lock(db_path) -> None:
    """If the cross-process gateway_lock row points at a pid that no longer
    lives (e.g. the holder was SIGKILL'd), release it so the org can resume.
    Idempotent — also resets stuck rows older than 5 minutes regardless.
    """
    with connect(db_path) as c:
        row = c.execute(
            "SELECT holder, acquired_ts FROM gateway_lock WHERE id=1"
        ).fetchone()
        if row is None or not row["holder"]:
            return
        holder = row["holder"]
        acquired = row["acquired_ts"] or 0.0
        age = time.time() - float(acquired) if acquired else 0.0
        # Holder format is "pid=<n>" (see gateway.py).
        pid = None
        if isinstance(holder, str) and holder.startswith("pid="):
            try:
                pid = int(holder[4:])
            except ValueError:
                pid = None
        stale = (pid is not None and not _pid_alive(pid)) or age > 300.0
        if stale:
            c.execute("UPDATE gateway_lock SET holder=NULL WHERE id=1")
            write_audit(
                c, event="gateway.lock.swept", actor_id=None,
                payload={"prev_holder": holder, "age_seconds": int(age)},
            )
            logger.info("swept stale gateway lock (prev_holder=%s, age=%ds)",
                        holder, int(age))


class GroundTruthError(RuntimeError):
    """Raised when a self-grading composite is not explicitly allowed."""


def _check_ground_truth_gate(paths: Paths) -> None:
    """Refuse to start if the composite is wholly self-graded.

    A composite that depends only on agent-internal signals (peer/manager
    review, reports growth, outcomes) can be gamed by the org itself —
    there is no exogenous correction. We require either:
      * `composite_weights.founder_eval >= 0.20`, OR
      * `min_composite_components >= 2` AND outcomes weight > 0,
    OR `allow_self_grading: true` (explicit Founder acknowledgement).
    """
    try:
        from ..config import CompanyConfig
        cfg = CompanyConfig.load(paths.company_yaml)
    except Exception:
        return
    if getattr(cfg, "allow_self_grading", False):
        return
    cw = cfg.composite_weights
    fe = float(getattr(cw, "founder_eval", 0.0) or 0.0)
    out = float(getattr(cw, "outcomes", 0.0) or 0.0)
    min_components = int(getattr(cfg, "min_composite_components", 1) or 1)
    if fe >= 0.20:
        return
    if min_components >= 2 and out > 0.0:
        return
    raise GroundTruthError(
        "ground-truth gate: this company has founder_eval weight "
        f"{fe:.2f} and min_composite_components={min_components}. "
        "Either set composite_weights.founder_eval >= 0.20 (and run "
        "`ai-organism founder eval` regularly), or set min_composite_components >= 2, "
        "or set `allow_self_grading: true` in company.yaml to acknowledge "
        "that this is a self-grading deployment."
    )


class Scheduler:
    def __init__(
        self,
        *,
        paths: Paths,
        registry: OrgRegistry,
        runtime: Runtime,
        roles: dict[str, RoleTemplate],
        weights: Weights | None = None,
        core_caps: tuple[int, int] | None = None,
        schedule_idle_agents: bool = True,
        auto_cycle: bool = False,
        sleep_enabled: bool = False,
        briefing_enabled: bool = False,
    ) -> None:
        _check_ground_truth_gate(paths)
        self.paths = paths
        self.registry = registry
        self.runtime = runtime
        self.roles = roles
        self.w = weights or Weights()
        self.core_caps = core_caps
        # When False, agents with no unread messages and no open tasks are not
        # scheduled — an idle company doesn't burn tokens on no-op turns.
        # (Constructor default True preserves legacy behavior for direct
        # embedders/tests; the CLI wires CompanyConfig.schedule_idle_agents.)
        self.schedule_idle_agents = bool(schedule_idle_agents)
        # When True, each completed review period is closed autonomously:
        # KPIs → composites → promotion/fire → organism tick → hires.
        self.auto_cycle = bool(auto_cycle)
        # When True, an idle organism dreams: one memory-consolidation pass
        # per idle wait (see agent/sleep.py). Constructor default False keeps
        # legacy/test runs free; the CLI wires CompanyConfig.sleep_enabled.
        self.sleep_enabled = bool(sleep_enabled)
        self._sleeper = None  # built lazily on first idle
        # When True, the CEO delivers a throttled Founder briefing (see
        # briefing.py). Same ctor-False / config-True split as sleep.
        self.briefing_enabled = bool(briefing_enabled)
        self._briefer_obj = None  # built lazily
        self.control = ControlState(paths.db_path)
        self.swept_on_init = sweep_crashed_turns(paths.db_path)
        if self.swept_on_init:
            logger.warning("recovered %d crashed turn(s) on startup: %s",
                           len(self.swept_on_init), self.swept_on_init)
        # Background jobs claimed by a worker that died are stuck 'running'
        # forever; their agents poll them indefinitely. Fail them here.
        try:
            from ..jobs import JobsRegistry
            swept_jobs = JobsRegistry(paths.db_path).sweep_orphaned()
            if swept_jobs:
                logger.warning("failed %d orphaned background job(s) on startup: %s",
                               len(swept_jobs), swept_jobs)
        except Exception:  # pragma: no cover - a sweep must never block startup
            logger.debug("orphaned-job sweep failed (continuing)", exc_info=True)
        _sweep_stale_gateway_lock(paths.db_path)

    @staticmethod
    def _staleness_seconds(row, now: datetime) -> float | None:
        """Seconds since the agent's last turn; None = never ran (max stale)."""
        last = row["last_turn_ts"]
        if not last:
            return None
        try:
            return max(0.0, (now - datetime.fromisoformat(last)).total_seconds())
        except ValueError:
            return 1800.0

    def _score(self, row, staleness: float) -> float:
        """``staleness`` is 0..1 *relative to the most-idle eligible agent*
        (see pick_next). Raw seconds used to dominate every other term by
        three orders of magnitude — an agent idle a few minutes longer always
        beat one with a fresh Founder directive, so urgency never influenced
        scheduling. Relative normalization keeps the weights commensurate at
        any turn cadence: the most-idle agent carries the full staleness
        weight (no starvation), and one unread message still outranks any
        amount of idleness.
        """
        rank = row["rank"]
        pinned = row["pinned"] or 0
        unread = row["unread"] or 0
        rank_inv = 1.0 / max(1, rank)
        urgency = float(unread)
        return (
            self.w.urgency * urgency
            + self.w.rank_inverse * rank_inv
            + self.w.staleness * staleness
            + self.w.pinned * pinned
        )

    def _candidate_rows(self) -> list:
        with connect(self.paths.db_path) as c:
            return c.execute(
                """
                SELECT a.id, a.role, a.rank,
                       s.last_turn_ts, s.pinned, s.tokens_today, s.tokens_day,
                       s.last_seen_message_id, s.consec_fail_turns,
                       s.next_eligible_ts,
                       (SELECT COUNT(*) FROM messages m
                          WHERE m.recipient_id = a.id
                            AND m.id > COALESCE(s.last_seen_message_id, 0)
                       ) AS unread,
                       -- Tasks the agent could work on now: not those waiting
                       -- for a subtask somebody has, nor those it was set aside from
                       -- (see _note_progress) unless they changed since.
                       (SELECT COUNT(*) FROM tasks t
                          WHERE t.owner_id = a.id
                            AND t.status IN ('open','in_progress')
                            AND t.updated_ts > COALESCE(p.value, '')
                            AND NOT EXISTS (
                                SELECT 1 FROM tasks k JOIN agents o ON o.id = k.owner_id
                                 WHERE k.parent_id = t.id AND o.status = 'active'
                                   AND k.status IN ('open','in_progress'))
                       ) AS open_tasks
                  FROM agents a
                  LEFT JOIN scheduler_state s ON s.agent_id = a.id
                  LEFT JOIN runtime_state p ON p.key = 'parked:' || a.id
                 WHERE a.status='active'
                """
            ).fetchall()

    def _is_idle(self, r) -> bool:
        """No unread mail and no open tasks — a turn would be a paid no-op."""
        return (r["unread"] or 0) == 0 and (r["open_tasks"] or 0) == 0

    def pick_next(self) -> str | None:
        now_iso_ = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        rows = self._candidate_rows()
        if not rows:
            return None
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        eligible = []
        for r in rows:
            role = self.roles.get(r["role"])
            if role is None:
                continue
            cap = role.authority.budget_tokens_per_day
            spent = (r["tokens_today"] or 0) if (r["tokens_day"] == today) else 0
            if cap > 0 and spent >= cap:
                continue
            # Per-agent backoff after repeated failures: skip until the
            # cooldown timestamp has passed.
            ne = r["next_eligible_ts"]
            if ne and ne > now_iso_:
                continue
            # Idle skip: don't spend a turn (an LLM call) on an agent with
            # nothing in its inbox and nothing on its plate.
            if not self.schedule_idle_agents and self._is_idle(r):
                continue
            eligible.append(r)
        if not eligible:
            return None
        # Ordinal staleness: each agent's idle time is ranked within the
        # eligible cohort (never-run = most idle; ties share a rank) and
        # mapped to 0..1, most-idle = 1. Scale-free, so fairness holds whether
        # turns are milliseconds (tests) or minutes (production) apart, and
        # the least-recently-run agent always carries the full staleness
        # weight — no starvation.
        now = datetime.now(timezone.utc)
        raw = {r["id"]: self._staleness_seconds(r, now) for r in eligible}
        eff = {aid: (float("inf") if v is None else v) for aid, v in raw.items()}
        distinct = sorted(set(eff.values()))
        if len(distinct) > 1:
            pos = {v: i / (len(distinct) - 1) for i, v in enumerate(distinct)}
            stale = {aid: pos[v] for aid, v in eff.items()}
        else:
            stale = {aid: 1.0 for aid in eff}
        scored = sorted(eligible,
                        key=lambda r: self._score(r, stale[r["id"]]),
                        reverse=True)
        return scored[0]["id"]

    def triage(self) -> tuple[str, float | None]:
        """Explain the scheduler's state so a run loop can wait wisely.

        Returns ``(kind, wait_seconds)``:
          * ``("ready", 0.0)``    — an agent is schedulable right now.
          * ``("backoff", s)``    — actionable agents exist but all are in
                                    failure backoff; the soonest exits in ``s``.
          * ``("idle", None)``    — agents are alive and under budget but have
                                    no unread mail and no open tasks (only when
                                    ``schedule_idle_agents`` is off). New work
                                    (a directive) makes them ready again.
          * ``("blocked", None)`` — every agent is over its daily token budget
                                    (resets at UTC midnight).
          * ``("none", None)``    — no schedulable agents exist at all.
        """
        now = datetime.now(timezone.utc)
        now_iso_ = now.isoformat(timespec="microseconds")
        today = now.strftime("%Y-%m-%d")
        rows = self._candidate_rows()
        if not rows:
            return ("none", None)
        soonest: float | None = None
        idle_seen = False
        blocked_seen = False
        for r in rows:
            role = self.roles.get(r["role"])
            if role is None:
                continue
            cap = role.authority.budget_tokens_per_day
            spent = (r["tokens_today"] or 0) if (r["tokens_day"] == today) else 0
            if cap > 0 and spent >= cap:
                blocked_seen = True
                continue  # budget-blocked; won't change until UTC rollover
            ne = r["next_eligible_ts"]
            if ne and ne > now_iso_:
                try:
                    secs = (datetime.fromisoformat(ne) - now).total_seconds()
                except ValueError:
                    secs = _IDLE_SLEEP_S
                soonest = secs if soonest is None else min(soonest, secs)
                continue
            if not self.schedule_idle_agents and self._is_idle(r):
                idle_seen = True
                continue
            return ("ready", 0.0)
        if soonest is not None:
            return ("backoff", max(0.0, soonest))
        if idle_seen:
            return ("idle", None)
        if blocked_seen:
            return ("blocked", None)
        return ("none", None)

    def next_eligible_in_seconds(self) -> float | None:
        """Back-compat wrapper over :meth:`triage`.

        Returns ``0.0`` when ready, seconds until the soonest backoff exit,
        or ``None`` when no work is possible without external change.
        """
        kind, wait = self.triage()
        if kind == "ready":
            return 0.0
        if kind == "backoff":
            return wait
        return None

    def _hydrate(self, agent_id: str) -> Agent | None:
        rec = self.registry.get(agent_id)
        if rec is None or rec.status != "active":
            return None
        role = self.roles.get(rec.role)
        if role is None:
            return None
        return Agent.hydrate(self.paths, rec, role, core_caps=self.core_caps)

    async def _drain_jobs(self, *, max_jobs: int = 5) -> int:
        """Drain pending background jobs.

        Each job is claimed atomically (status pending→running) and then
        re-invoked using the original tool with a freshly-hydrated agent
        context. The agent receives the result via ``jobs.poll``. Failures
        are caught and persisted; this loop must never raise.
        """
        from ..jobs import JobsRegistry
        from ..agent.tools import ToolContext
        from ..bus import MessageBus
        from ..tasks import TaskRegistry
        from ..reviews import ReviewStore
        jr = JobsRegistry(self.paths.db_path)
        runtime = self.runtime
        bus = MessageBus(self.paths.db_path)
        drained = 0
        for _ in range(max(1, int(max_jobs))):
            job = jr.claim_next()
            if job is None:
                break
            agent = self._hydrate(job.agent_id)
            if agent is None:
                jr.finish(job.id, ok=False, output="agent no longer active")
                drained += 1
                continue
            tool = runtime.tools.get(job.tool)
            if tool is None:
                jr.finish(job.id, ok=False, output=f"unknown tool: {job.tool}")
                drained += 1
                continue
            ctx = ToolContext(
                agent_id=agent.record.id,
                core_memory=agent.core_memory,
                episodic=agent.episodic,
                bus=bus,
                tasks=TaskRegistry(self.paths.db_path),
                reviews=ReviewStore(self.paths.db_path),
                registry=self.registry,
                current_period="background",
                paths=self.paths,
                role_tools=list(agent.role.tools or []),
                role_template=agent.role,
                evidence_required=getattr(runtime, "_evidence_required", False),
                shell_tools_enabled=getattr(runtime, "_shell_tools_enabled", True),
                shell_auto_approve=getattr(runtime, "_shell_auto_approve", []),
            )
            try:
                result = await tool.fn(ctx, job.args)
                jr.finish(job.id, ok=bool(result.ok), output=str(result.output))
            except Exception as exc:  # noqa: BLE001
                jr.finish(job.id, ok=False,
                          output=f"raised: {type(exc).__name__}: {exc}")
                logger.warning("background job #%s (%s) raised: %s: %s",
                               job.id, job.tool, type(exc).__name__, exc)
            drained += 1
        return drained

    def _record_vitals_snapshot(self) -> None:
        """Append a throttled vital-signs snapshot for the dashboard sparkline.

        Best-effort: a monitoring write must never disturb a turn.
        """
        try:
            from ..config import CompanyConfig
            from ..vitals import record_snapshot
            try:
                budget = int(CompanyConfig.load(self.paths.company_yaml)
                             .tokens_per_day_global or 0)
            except Exception:
                budget = 0
            # One heartbeat per completed turn — the trace is "vitality over
            # activity". record_snapshot still prunes to a bounded history.
            record_snapshot(self.paths.db_path, token_budget=budget, min_interval_s=0)
        except Exception:  # pragma: no cover - telemetry is non-critical
            logger.debug("vitals snapshot failed (continuing)", exc_info=True)

    async def tick(self) -> dict | None:
        if self.control.is_paused():
            return None
        # Drain background jobs first so deferred work makes forward progress
        # even on busy ticks.
        try:
            await self._drain_jobs()
        except Exception:  # pragma: no cover - drain must never break a tick
            logger.exception("background job drain failed (continuing tick)")
        agent_id = self.pick_next()
        if not agent_id:
            return None
        agent = self._hydrate(agent_id)
        if agent is None:
            return None
        from ..llm.gateway import BudgetExceededError
        try:
            result = await self.runtime.run_turn(agent)
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except BudgetExceededError:
            # Global daily budget exhausted — a clean stop condition for the
            # caller, not a per-agent fault.
            raise
        except Exception as e:  # noqa: BLE001
            # The turn was already recorded as failed and the agent put in
            # exponential backoff (run_turn → fail_turn). One bad call must
            # not kill the whole organism: log it and let the scheduler
            # route around the failing agent.
            logger.warning(
                "turn failed for %s: %s: %s (backoff applied; continuing)",
                agent_id, type(e).__name__, e,
            )
            return None
        if result is not None:
            self._note_progress(agent, result)
            # Record the heartbeat here (not in run()) so the CLI `run` loop —
            # which drives tick() directly and is what the dashboard launches —
            # also feeds the vital-signs sparkline.
            self._record_vitals_snapshot()
            # Close the review period if this turn completed one: KPIs →
            # composites → promotion/fire → breeding → hires, autonomously.
            self._maybe_close_period()
            # A busy org still reports up: deliver the Founder briefing when
            # the daily throttle says one is due.
            await self.maybe_brief()
        return result

    # ---- stalled agents ----

    # Successful calls that do not move a task forward: looking around, and
    # talking about the task instead of working on it.
    _NOT_PROGRESS = ("memory.", "message.", "founder.", "task.list", "task.show",
                     "task.tree", "fs.read", "fs.list", "jobs.", "playbook.", "genome.",
                     "skill.search", "review.")

    def _note_progress(self, agent: Agent, result: dict) -> None:
        """Set an agent aside when its turns stop achieving anything.

        An agent with an open task is scheduled again and again. When it cannot
        move the task (missing access, waiting for an approval) that meant paying
        for the same "still blocked" reply until the token budget ran out. After
        ``stall_turns`` such turns it now waits for mail or a task change, and
        whoever gave it the task hears about it once.
        """
        limit = int(getattr(self.runtime, "_stall_turns", 0) or 0)
        aid = agent.record.id
        if limit <= 0:
            return
        outputs = result.get("tool_outputs") or []
        waiting = any(o.get("queued") for o in outputs)
        moved = any(o.get("ok") and not o["tool"].startswith(self._NOT_PROGRESS)
                    for o in outputs)
        owned = result.get("owned_tasks") or []
        try:
            # Mail woke it, or it got something done: it is in play again.
            if moved or result.get("had_mail"):
                self.control.set(f"parked:{aid}", None)
            if moved or not owned:
                self.control.set(f"stalled:{aid}", None)
                return
            n = int(self.control.get(f"stalled:{aid}") or 0) + 1
            if waiting and len(owned) == 1:
                n = limit  # nothing else to do until the Founder decides
            self.control.set(f"stalled:{aid}", str(n))
            if n < limit:
                return
            self.control.set(f"stalled:{aid}", None)
            self.control.set(f"parked:{aid}",
                             datetime.now(timezone.utc).isoformat(timespec="microseconds"))
            if waiting:
                return  # the Founder's decision arrives as mail and wakes it
            tasks = ", ".join(result["owned_tasks"])
            # Whoever asked for the work can unblock it or give it to someone
            # else; the manager only when that is the Founder or the agent.
            with connect(self.paths.db_path) as c:
                row = c.execute("SELECT creator_id FROM tasks WHERE id=?",
                                (result["owned_tasks"][0],)).fetchone()
            asker = row["creator_id"] if row else None
            to = asker if asker and asker != aid else agent.record.manager_id
            self.runtime.bus.send(
                sender_id=aid, recipient_id=to, kind="report",
                subject=f"{agent.record.name} is stuck on {tasks}",
                body=(f"No progress in {n} turns, so {aid} is waiting. Last words: "
                      f"{(result.get('prose') or '(none)')[:600]}\n"
                      "To get it moving: answer with message.send, or give the task to "
                      "someone who can do it with task.assign."))
            with connect(self.paths.db_path) as c:
                write_audit(c, event="agent.parked", actor_id=aid,
                            payload={"tasks": result["owned_tasks"], "turns": n})
        except Exception:  # noqa: BLE001 - bookkeeping must never break a turn
            logger.debug("stall check failed (continuing)", exc_info=True)

    # ---- autonomous period close (the evolutionary cycle) ----

    def _maybe_close_period(self) -> None:
        """If a review period just completed, close it (best-effort).

        Idempotence: the period label is recorded in ``runtime_state``
        (``last_closed_period``) *before* running the cycle so a repeatedly
        failing cycle can't re-fire on every subsequent turn; each step is
        also individually idempotent (promotion_events / organism_events),
        so `ai-organism review run` / `promotion run` can always be re-run
        manually after a logged failure.
        """
        if not self.auto_cycle:
            return
        try:
            size = max(1, int(self.runtime.review_period_turns))
            with connect(self.paths.db_path) as c:
                n = int(c.execute("SELECT COUNT(*) AS n FROM turns").fetchone()["n"])
            completed = n // size
            if completed < 1:
                return
            period = f"P{completed:04d}"
            if self.control.get("last_closed_period") == period:
                return
            self.control.set("last_closed_period", period)
            self._run_period_cycle(period=period, size=size, completed=completed)
        except Exception:  # noqa: BLE001 - the cycle must never break turns
            logger.exception("autonomous period close failed (continuing); "
                             "run `ai-organism review run` / `promotion run` manually")
            try:
                with connect(self.paths.db_path) as c:
                    write_audit(c, event="period.autoclose.failed", actor_id=None,
                                payload={"detail": "see worker logs"})
            except Exception:
                pass

    def _run_period_cycle(self, *, period: str, size: int, completed: int) -> None:
        """Collect KPIs, finalize composites, apply selection, breed, hire."""
        from ..config import CompanyConfig
        from ..org.promotion import PromotionEngine
        from ..reviews.period import ReviewPeriod

        cfg = CompanyConfig.load(self.paths.company_yaml)

        # The period's turn window, mirroring Runtime._derive_period's
        # count-based labels: period N covers the Nth block of `size` turns.
        with connect(self.paths.db_path) as c:
            srow = c.execute("SELECT ts FROM turns ORDER BY id LIMIT 1 OFFSET ?",
                             ((completed - 1) * size,)).fetchone()
            erow = c.execute("SELECT ts FROM turns ORDER BY id LIMIT 1 OFFSET ?",
                             (completed * size - 1,)).fetchone()
        start_ts = srow["ts"] if srow else None
        end_ts = erow["ts"] if erow else None

        rp = ReviewPeriod(
            paths=self.paths, registry=self.registry, period=period,
            start_ts=start_ts, end_ts=end_ts,
            composite_weights=cfg.composite_weights.model_dump(),
            min_components=cfg.min_composite_components,
            min_outcome_tasks=cfg.min_outcome_tasks,
        )
        rp.collect_kpis()
        finals = rp.finalize()

        population = None
        pc = cfg.population
        if pc is not None and pc.enabled:
            from ..organism.population import PopulationDynamics, PopulationPolicy
            population = PopulationDynamics(
                self.paths.db_path,
                PopulationPolicy(
                    enabled=True,
                    min_population=pc.min_population,
                    min_per_organ=pc.min_per_organ,
                    max_cull_fraction=pc.max_cull_fraction,
                    min_cull_fraction=pc.min_cull_fraction,
                    per_capita_daily_tokens=pc.per_capita_daily_tokens,
                    require_regeneration=pc.require_regeneration,
                    allow_backfilled_niche_fire=pc.allow_backfilled_niche_fire,
                ),
                daily_budget=int(cfg.tokens_per_day_global or 0),
            )
        economy = None
        ec = getattr(cfg, "economy", None)
        if ec is not None and ec.enabled and ec.starvation_enabled:
            from ..organism.economy import EnergyLedger
            economy = EnergyLedger(self.paths.db_path,
                                   seed_energy=int(ec.seed_energy))
        engine = PromotionEngine(
            paths=self.paths, registry=self.registry, role_templates=self.roles,
            thresholds=(cfg.promotion_thresholds.promote,
                        cfg.promotion_thresholds.demote,
                        cfg.promotion_thresholds.fire),
            population=population,
            economy=economy,
            starvation_threshold=float(getattr(ec, "starvation_threshold",
                                               -10_000) if ec else -10_000),
        )
        res = engine.apply(period)

        organism = None
        if getattr(cfg, "organism_enabled", False):
            from ..organism import Organism, organism_config_from_company
            organism = Organism(paths=self.paths,
                                config=organism_config_from_company(cfg))
            organism.tick(period)  # mine skills, refresh playbooks, pre-breed

        filled = engine.fill_open_vacancies(
            carryover_enabled=cfg.memory_carryover_enabled,
            core_caps=self.core_caps, organism=organism,
            review_period_turns=size,
        )

        niche_actions: list = []
        if getattr(cfg, "speciation_enabled", False):
            from ..organism.niche import NicheDynamics, NichePolicy
            niche = NicheDynamics(
                paths=self.paths, registry=self.registry,
                policy=NichePolicy(
                    enabled=True,
                    backlog_per_agent_grow=cfg.niche_backlog_per_agent_grow,
                    min_backlog_grow=cfg.niche_min_backlog_grow,
                    idle_window_minutes=cfg.niche_idle_window_minutes,
                    collapse_min_agents=cfg.niche_collapse_min_agents,
                ),
                population=population,
            )
            niche_actions = niche.apply(period)
            if any(a.kind == "grow_role" for a in niche_actions):
                filled += engine.fill_open_vacancies(
                    carryover_enabled=cfg.memory_carryover_enabled,
                    core_caps=self.core_caps, organism=organism,
                    review_period_turns=size,
                )

        # Ask managers to review their reports during the NEW period, so the
        # next composite has manager signal without Founder intervention.
        next_period = f"P{completed + 1:04d}"
        try:
            ReviewPeriod(
                paths=self.paths, registry=self.registry, period=next_period,
            ).request_manager_reviews(self.runtime.bus)
        except Exception:  # noqa: BLE001 - review nudges are best-effort
            logger.debug("manager review requests failed", exc_info=True)

        with connect(self.paths.db_path) as c:
            write_audit(c, event="period.autoclosed", actor_id=None,
                        payload={
                            "period": period,
                            "scored": sum(1 for b in finals.values()
                                          if b.score is not None),
                            "actions": [
                                {"kind": a.kind, "agent_id": a.agent_id}
                                for a in res.actions
                            ],
                            "hired": len(filled),
                            "niche_actions": [
                                {"kind": a.kind, "role": a.role}
                                for a in niche_actions
                            ],
                        })
        logger.info("period %s auto-closed: %d scored, %d actions, %d hired",
                    period, len(finals), len(res.actions), len(filled))

    # ---- sleep & dreams (idle-time memory consolidation) ----

    def _sleep_consolidator(self):
        if self._sleeper is None:
            from ..agent.sleep import SleepConsolidator, sleep_config_from_company
            from ..config import CompanyConfig
            try:
                cfg = CompanyConfig.load(self.paths.company_yaml)
            except Exception:  # noqa: BLE001
                cfg = None
            knobs = sleep_config_from_company(cfg) if cfg is not None else {}
            knobs.pop("enabled", None)
            self._sleeper = SleepConsolidator(
                self.paths, self.runtime.gateway,
                company_name=getattr(self.runtime, "company_name", "the company"),
                **knobs,
            )
        return self._sleeper

    async def sleep_one(self) -> str | None:
        """Give one idle agent a consolidation pass ("a dream").

        Called by run loops when triage says idle. Consolidates the first
        eligible agent (enough new episodic memory + past the interval
        throttle) and returns its id, or None when nobody is due — the
        caller then treats idle as before. Never raises.
        """
        if not self.sleep_enabled:
            return None
        try:
            sleeper = self._sleep_consolidator()
            for rec in self.registry.all_active():
                agent = self._hydrate(rec.id)
                if agent is None:
                    continue
                res = await sleeper.consolidate(agent)
                if not res.skipped:
                    logger.info("%s dreamed: %d lesson(s) from %d memories",
                                rec.id, len(res.lessons), res.entries)
                    return rec.id
        except Exception:  # noqa: BLE001 - sleep must never break the loop
            logger.debug("sleep pass failed (continuing)", exc_info=True)
        return None

    # ---- daily Founder briefing ----

    def _briefer(self):
        if self._briefer_obj is None:
            from ..briefing import Briefer, briefing_config_from_company
            from ..config import CompanyConfig
            try:
                cfg = CompanyConfig.load(self.paths.company_yaml)
            except Exception:  # noqa: BLE001
                cfg = None
            knobs = briefing_config_from_company(cfg) if cfg is not None else {}
            knobs.pop("enabled", None)
            self._briefer_obj = Briefer(
                self.paths, self.runtime.gateway,
                company_name=getattr(self.runtime, "company_name", "the company"),
                **knobs,
            )
        return self._briefer_obj

    async def maybe_brief(self) -> bool:
        """Deliver the Founder briefing if one is due (throttled; never raises)."""
        if not self.briefing_enabled:
            return False
        try:
            res = await self._briefer().compose()
            if not res.skipped:
                logger.info("daily briefing delivered by %s (%d tokens%s)",
                            res.author_id, res.tokens,
                            ", fallback fact sheet" if res.fallback else "")
                return True
        except Exception:  # noqa: BLE001 - the briefing must never break the loop
            logger.debug("briefing pass failed (continuing)", exc_info=True)
        return False

    async def run(self, max_turns: int) -> list[dict]:
        """Run up to ``max_turns`` turns, waiting through transient idleness.

        An empty tick is triaged via :meth:`triage` rather than treated as
        "stop":

          * paused                 → stay alive and poll until resume/shutdown.
          * agents in backoff      → sleep until the soonest one is eligible.
          * no work possible       → return (no active agents, everyone idle
                                     with nothing to do, or all agents over
                                     their daily token budget).

        A failed turn does not raise here (see :meth:`tick`); the one
        exception that stops the loop is the global daily token budget,
        which is a clean halt rather than an error.
        """
        from ..llm.gateway import BudgetExceededError
        results: list[dict] = []
        while len(results) < max_turns:
            if self.control.is_shutdown_requested():
                break
            if self.control.is_paused():
                # Honour pause but stay alive so resume from CLI/dashboard works.
                await asyncio.sleep(_IDLE_SLEEP_S)
                continue
            try:
                r = await self.tick()
            except BudgetExceededError:
                logger.warning("global daily token budget exhausted; stopping run")
                break
            if r is not None:
                results.append(r)
                continue
            kind, wait = self.triage()
            if kind == "backoff":
                await asyncio.sleep(min(max(wait or 0.0, _IDLE_SLEEP_S),
                                        _MAX_IDLE_SLEEP_S))
                continue
            if kind == "ready":
                # tick() returned None despite eligible agents (e.g. a turn
                # just failed, or a race with a fire) — brief pause, retry.
                await asyncio.sleep(_IDLE_SLEEP_S)
                continue
            if kind == "idle":
                if await self.sleep_one():
                    continue  # someone dreamed; check for new work again
                if await self.maybe_brief():
                    continue  # the CEO briefed the Founder; re-check for work
            break  # idle / blocked / none → genuinely no work left
        return results

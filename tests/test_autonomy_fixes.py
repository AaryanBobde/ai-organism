"""Regression tests for the autonomy/robustness fixes.

  * A failing backend no longer kills the run loop — the turn is recorded as
    failed, the agent backs off, and the scheduler keeps going.
  * BudgetExceededError stops Scheduler.run cleanly instead of crashing.
  * Idle agents (no unread mail, no open tasks) are not scheduled when
    schedule_idle_agents=False, so an idle company burns no tokens.
  * The scheduler auto-closes completed review periods: composites are
    finalized and promotion actions applied without any CLI intervention.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ai_organism.agent.builtin_tools import register_builtin_tools
from ai_organism.agent.runtime import Runtime
from ai_organism.agent.tools import ToolRegistry
from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.bus import MessageBus
from ai_organism.config import load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.llm.gateway import BudgetExceededError, LLMGateway
from mock_llm import MockBackend
from ai_organism.org import OrgRegistry
from ai_organism.scheduler import Scheduler
from ai_organism.storage.paths import Paths


@pytest.fixture()
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _build(workspace: Paths, gateway, **sched_kw):
    reg = OrgRegistry(workspace.db_path)
    roles = load_role_templates(workspace.roles_dir)
    name_to_id = seed_default_org(workspace, reg, roles)
    bus = MessageBus(workspace.db_path)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    runtime = Runtime(
        paths=workspace, gateway=gateway, bus=bus, tools=tools,
        company_name="X", company_mission="m", product_brief="b",
        max_steps=2, **sched_kw.pop("runtime_kw", {}),
    )
    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime,
                      roles=roles, **sched_kw)
    return sched, reg, bus, name_to_id


class _FlakyBackend:
    """Fails the first N calls, then behaves like the mock."""
    name = "flaky"

    def __init__(self, fail_first: int) -> None:
        self._remaining = fail_first
        self._mock = MockBackend()

    async def complete(self, req):
        if self._remaining > 0:
            self._remaining -= 1
            raise ConnectionError("simulated transient API failure")
        return await self._mock.complete(req)


class _BudgetBackend:
    name = "budget"

    async def complete(self, req):
        raise BudgetExceededError("global daily token budget exhausted: 10/10")


# ---- crash resilience ----

def test_backend_failure_does_not_kill_run(workspace: Paths) -> None:
    sched, _, _, _ = _build(workspace, LLMGateway(_FlakyBackend(fail_first=2)))
    results = asyncio.run(sched.run(3))
    # The two failures were absorbed (turn recorded failed + backoff);
    # the run continued and completed turns once the backend recovered.
    assert len(results) == 3
    with connect(workspace.db_path) as c:
        failed = c.execute(
            "SELECT COUNT(*) AS n FROM turn_runs WHERE status='failed'"
        ).fetchone()["n"]
    assert failed == 2


def test_budget_exhaustion_stops_run_cleanly(workspace: Paths) -> None:
    sched, _, _, _ = _build(workspace, LLMGateway(_BudgetBackend()))
    results = asyncio.run(sched.run(5))  # must not raise
    assert results == []


# ---- idle-agent scheduling ----

def test_idle_agents_not_scheduled_when_disabled(workspace: Paths) -> None:
    sched, _, _, _ = _build(workspace, LLMGateway(MockBackend()),
                            schedule_idle_agents=False)
    # Freshly seeded org: no directives, no tasks → nobody schedulable.
    assert sched.pick_next() is None
    assert sched.triage() == ("idle", None)
    results = asyncio.run(sched.run(3))
    assert results == []  # zero turns, zero token burn


def test_directive_wakes_idle_org(workspace: Paths) -> None:
    sched, _, bus, name_to_id = _build(workspace, LLMGateway(MockBackend()),
                                       schedule_idle_agents=False)
    ada = name_to_id["Ada"]
    bus.send(sender_id=None, recipient_id=ada, kind="directive",
             body="Ship it", subject="Founder directive")
    assert sched.pick_next() == ada
    kind, wait = sched.triage()
    assert kind == "ready" and wait == 0.0


def test_legacy_default_schedules_idle_agents(workspace: Paths) -> None:
    sched, _, _, _ = _build(workspace, LLMGateway(MockBackend()))
    assert sched.pick_next() is not None  # constructor default = legacy


# ---- autonomous period close ----

def test_auto_cycle_closes_period_and_applies_promotions(workspace: Paths) -> None:
    sched, reg, bus, name_to_id = _build(
        workspace, LLMGateway(MockBackend()),
        auto_cycle=True,
        runtime_kw={"review_period_turns": 3},
    )
    # Give every agent unread work so turns actually run.
    for aid in name_to_id.values():
        bus.send(sender_id=None, recipient_id=aid, kind="directive",
                 body="work", subject="go")
    results = asyncio.run(sched.run(4))  # crosses the 3-turn period boundary
    assert len(results) == 4
    assert sched.control.get("last_closed_period") == "P0001"
    with connect(workspace.db_path) as c:
        autoclosed = c.execute(
            "SELECT COUNT(*) AS n FROM audit_log WHERE event='period.autoclosed'"
        ).fetchone()["n"]
        finalized = c.execute(
            "SELECT COUNT(*) AS n FROM audit_log "
            "WHERE event='review.period.finalize'"
        ).fetchone()["n"]
    assert autoclosed == 1
    assert finalized == 1
    # Manager review requests for the new period went out on the bus.
    with connect(workspace.db_path) as c:
        reqs = c.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE kind='review.request'"
        ).fetchone()["n"]
    assert reqs > 0


def test_auto_cycle_off_by_default_in_scheduler(workspace: Paths) -> None:
    sched, _, bus, name_to_id = _build(
        workspace, LLMGateway(MockBackend()),
        runtime_kw={"review_period_turns": 2},
    )
    for aid in name_to_id.values():
        bus.send(sender_id=None, recipient_id=aid, kind="directive",
                 body="work", subject="go")
    asyncio.run(sched.run(3))
    assert sched.control.get("last_closed_period") is None

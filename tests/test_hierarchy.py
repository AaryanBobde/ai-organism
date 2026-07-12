"""Hierarchy of two with cascade, fairness, and budgets."""
from __future__ import annotations

import asyncio
from collections import Counter
from pathlib import Path

import pytest

from ai_organism.agent.agent import Agent
from ai_organism.agent.builtin_tools import register_builtin_tools
from ai_organism.agent.runtime import Runtime
from ai_organism.agent.tools import ToolRegistry
from ai_organism.bootstrap import write_defaults
from ai_organism.bus import MessageBus
from ai_organism.config import CompanyConfig, load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.llm import build_gateway
from ai_organism.org import OrgRegistry
from ai_organism.scheduler import Scheduler
from ai_organism.scheduler.worker import Weights
from ai_organism.storage.paths import Paths


@pytest.fixture
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _build_company(workspace: Paths):
    cfg = CompanyConfig.load(workspace.company_yaml)
    roles = load_role_templates(workspace.roles_dir)
    reg = OrgRegistry(workspace.db_path)
    bus = MessageBus(workspace.db_path)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    gw = build_gateway("mock")
    runtime = Runtime(
        paths=workspace, gateway=gw, bus=bus, tools=tools,
        company_name=cfg.name, company_mission=cfg.mission, product_brief=cfg.product_brief,
    )
    return cfg, roles, reg, bus, tools, runtime


def test_directive_cascade_two_levels(workspace: Paths) -> None:
    """Founder -> CEO -> CTO -> back up to CEO. Mock backend simulates the cascade."""
    cfg, roles, reg, bus, tools, runtime = _build_company(workspace)
    ada = reg.hire("Ada", "ceo", 2)
    bab = reg.hire("Babbage", "cto", 3, manager_id=ada.id)
    Agent.hydrate(workspace, ada, roles["ceo"])
    Agent.hydrate(workspace, bab, roles["cto"])

    bus.send(sender_id=None, recipient_id=ada.id, kind="directive",
             subject="founder", body="Plan a Chrome extension.")

    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime, roles=roles)
    asyncio.run(sched.run(max_turns=6))

    with connect(workspace.db_path) as c:
        msgs = c.execute(
            "SELECT sender_id, recipient_id, kind FROM messages ORDER BY id"
        ).fetchall()

    pairs = [(m["sender_id"], m["recipient_id"], m["kind"]) for m in msgs]
    # founder -> ada (directive) -> at least once we expect ada -> babbage (directive)
    assert (None, ada.id, "directive") in pairs
    assert (ada.id, bab.id, "directive") in pairs
    # and babbage reports back to ada
    assert (bab.id, ada.id, "report") in pairs


def test_fairness_no_starvation(workspace: Paths) -> None:
    """With two equally active agents, neither should be starved over many turns."""
    cfg, roles, reg, bus, tools, runtime = _build_company(workspace)
    ada = reg.hire("Ada", "ceo", 2)
    bab = reg.hire("Babbage", "cto", 3, manager_id=ada.id)
    Agent.hydrate(workspace, ada, roles["ceo"])
    Agent.hydrate(workspace, bab, roles["cto"])

    # Tip the scheduler heavily toward staleness so rank doesn't dominate.
    sched = Scheduler(
        paths=workspace, registry=reg, runtime=runtime, roles=roles,
        weights=Weights(urgency=1.0, rank_inverse=0.1, staleness=2.0, pinned=0.0),
    )
    asyncio.run(sched.run(max_turns=10))

    with connect(workspace.db_path) as c:
        rows = c.execute("SELECT agent_id FROM turns").fetchall()
    counts = Counter(r["agent_id"] for r in rows)
    assert counts[ada.id] >= 2, counts
    assert counts[bab.id] >= 2, counts


def test_token_budget_enforced(workspace: Paths) -> None:
    """An agent over its daily budget must be skipped."""
    from datetime import datetime, timezone
    cfg, roles, reg, bus, tools, runtime = _build_company(workspace)
    ada = reg.hire("Ada", "ceo", 2)
    Agent.hydrate(workspace, ada, roles["ceo"])

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    huge = roles["ceo"].authority.budget_tokens_per_day + 1
    with connect(workspace.db_path) as c:
        c.execute(
            "UPDATE scheduler_state SET tokens_today=?, tokens_day=? WHERE agent_id=?",
            (huge, today, ada.id),
        )

    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime, roles=roles)
    picked = sched.pick_next()
    assert picked is None, f"expected over-budget agent to be skipped, got {picked}"


def test_restart_safe_scheduling(workspace: Paths) -> None:
    """Killing & rebuilding the Scheduler must not change priority decisions."""
    cfg, roles, reg, bus, tools, runtime = _build_company(workspace)
    ada = reg.hire("Ada", "ceo", 2)
    bab = reg.hire("Babbage", "cto", 3, manager_id=ada.id)
    Agent.hydrate(workspace, ada, roles["ceo"])
    Agent.hydrate(workspace, bab, roles["cto"])
    bus.send(sender_id=None, recipient_id=ada.id, kind="directive", body="x")

    sched1 = Scheduler(paths=workspace, registry=reg, runtime=runtime, roles=roles)
    asyncio.run(sched1.run(max_turns=2))

    # "Restart" — brand-new objects, same DB
    reg2 = OrgRegistry(workspace.db_path)
    bus2 = MessageBus(workspace.db_path)
    runtime2 = Runtime(
        paths=workspace, gateway=runtime.gateway, bus=bus2, tools=tools,
        company_name=cfg.name, company_mission=cfg.mission, product_brief=cfg.product_brief,
    )
    sched2 = Scheduler(paths=workspace, registry=reg2, runtime=runtime2, roles=roles)
    results = asyncio.run(sched2.run(max_turns=3))
    assert len(results) == 3
    with connect(workspace.db_path) as c:
        n_turns = c.execute("SELECT COUNT(*) AS n FROM turns").fetchone()["n"]
    assert n_turns == 5

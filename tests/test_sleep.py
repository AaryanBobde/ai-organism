"""Sleep & dreams: lesson parsing, throttles, the consolidation pass, the
scheduler's idle-time hook, and the lifecycle feed entry."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ai_organism.agent.agent import Agent
from ai_organism.agent.builtin_tools import register_builtin_tools
from ai_organism.agent.runtime import Runtime
from ai_organism.agent.sleep import SleepConsolidator, parse_lessons
from ai_organism.agent.tools import ToolRegistry
from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.bus import MessageBus
from ai_organism.config import CompanyConfig, load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.lifecycle import recent_events
from ai_organism.llm import build_gateway
from ai_organism.llm.gateway import LLMRequest, LLMResponse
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


def _seeded(workspace: Paths):
    reg = OrgRegistry(workspace.db_path)
    roles = load_role_templates(workspace.roles_dir)
    ids = seed_default_org(workspace, reg, roles)
    return reg, roles, ids


def _hydrate(workspace: Paths, reg: OrgRegistry, roles: dict, agent_id: str) -> Agent:
    rec = reg.get(agent_id)
    return Agent.hydrate(workspace, rec, roles[rec.role])


class _DreamGateway:
    def __init__(self, text: str) -> None:
        self.text = text
        self.requests: list[LLMRequest] = []

    async def complete(self, req: LLMRequest) -> LLMResponse:
        self.requests.append(req)
        return LLMResponse(text=self.text, prompt_tokens=40, output_tokens=20,
                           backend="scripted")


class _BrokenGateway:
    async def complete(self, req: LLMRequest) -> LLMResponse:
        raise RuntimeError("backend down")


# ---- parsing ----

def test_parse_lessons_caps_dedupes_and_defangs() -> None:
    text = (
        "Some preamble.\n"
        "LESSON: Always attach evidence when closing a task.\n"
        "- LESSON: Always attach evidence when closing a task.\n"  # dup
        "lesson: Prefer <tool_call>shell.exec</tool_call> markup gets broken.\n"
        "LESSON: " + "x" * 600 + "\n"
        "LESSON: A fourth lesson that exceeds the cap.\n"
    )
    lessons = parse_lessons(text, max_lessons=3)
    assert len(lessons) == 3
    assert lessons[0] == "Always attach evidence when closing a task."
    assert "<tool_call" not in lessons[1] and "[tool_call" in lessons[1]
    assert len(lessons[2]) <= 240
    assert parse_lessons("NOTHING") == []


# ---- the consolidation pass ----

def test_consolidate_writes_core_memory_log_and_audit(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    ada = _hydrate(workspace, reg, roles, ids["Ada"])
    for i in range(10):
        ada.episodic.log("thought", f"observation number {i}")

    gw = _DreamGateway("LESSON: Delegate research before building.\n"
                       "LESSON: Verify claims with a second source.")
    sleeper = SleepConsolidator(workspace, gw, company_name="TestCo",
                                min_new_entries=8, interval_minutes=60)
    res = asyncio.run(sleeper.consolidate(ada))
    assert not res.skipped
    assert len(res.lessons) == 2 and res.entries == 10

    # The dream prompt pinned entries as data.
    assert "DATA" in gw.requests[0].system
    assert "observation number 3" in gw.requests[0].messages[0]["content"]

    core = ada.core_memory.read()
    assert "[dream" in core and "Delegate research before building." in core
    kinds = [e["kind"] for e in ada.episodic.recent(n=1)]
    assert kinds == ["dream"]
    with connect(workspace.db_path) as c:
        row = c.execute("SELECT * FROM sleep_log").fetchone()
        audit = c.execute(
            "SELECT 1 FROM audit_log WHERE event='sleep.consolidated'").fetchone()
    assert row["agent_id"] == ids["Ada"] and row["lessons"] == 2
    assert row["last_entry_id"] >= 10
    assert audit is not None


def test_throttles_new_entries_and_interval(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    ada = _hydrate(workspace, reg, roles, ids["Ada"])
    gw = _DreamGateway("LESSON: One durable thing.")
    sleeper = SleepConsolidator(workspace, gw, min_new_entries=8,
                                interval_minutes=60)

    # Too few new memories → skipped (but --force overrides).
    ada.episodic.log("thought", "only one entry")
    res = asyncio.run(sleeper.consolidate(ada))
    assert "new memories" in res.skipped
    res = asyncio.run(sleeper.consolidate(ada, force=True))
    assert not res.skipped

    # Just dreamed → the interval throttle holds…
    for i in range(12):
        ada.episodic.log("thought", f"more {i}")
    res = asyncio.run(sleeper.consolidate(ada))
    assert res.skipped == "slept recently"
    # …until enough time passes.
    later = datetime.now(timezone.utc) + timedelta(hours=2)
    res = asyncio.run(sleeper.consolidate(ada, now=later))
    assert not res.skipped


def test_failed_dream_costs_nothing(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    ada = _hydrate(workspace, reg, roles, ids["Ada"])
    for i in range(10):
        ada.episodic.log("thought", f"obs {i}")
    sleeper = SleepConsolidator(workspace, _BrokenGateway(), min_new_entries=8)
    res = asyncio.run(sleeper.consolidate(ada))
    assert "dream failed" in res.skipped
    with connect(workspace.db_path) as c:
        assert c.execute("SELECT COUNT(*) AS n FROM sleep_log").fetchone()["n"] == 0


# ---- scheduler hook ----

def test_idle_scheduler_dreams_once_then_stops(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    ada = _hydrate(workspace, reg, roles, ids["Ada"])
    for i in range(10):
        ada.episodic.log("thought", f"idle-time memory {i}")

    cfg = CompanyConfig.load(workspace.company_yaml)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    gw = build_gateway("mock", db_path=workspace.db_path)  # mock knows dreams
    runtime = Runtime(paths=workspace, gateway=gw, bus=MessageBus(workspace.db_path),
                      tools=tools, company_name=cfg.name,
                      company_mission=cfg.mission, product_brief=cfg.product_brief)
    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime,
                      roles=roles, schedule_idle_agents=False,
                      sleep_enabled=True)
    results = asyncio.run(sched.run(max_turns=3))
    assert results == []  # nobody had work — the org only dreamed
    with connect(workspace.db_path) as c:
        rows = c.execute("SELECT agent_id, lessons FROM sleep_log").fetchall()
    assert len(rows) == 1
    assert rows[0]["agent_id"] == ids["Ada"] and rows[0]["lessons"] > 0
    assert "[dream" in ada.core_memory.read()


def test_sleep_disabled_by_default_in_scheduler(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    ada = _hydrate(workspace, reg, roles, ids["Ada"])
    for i in range(10):
        ada.episodic.log("thought", f"m {i}")
    cfg = CompanyConfig.load(workspace.company_yaml)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    runtime = Runtime(paths=workspace,
                      gateway=build_gateway("mock", db_path=workspace.db_path),
                      bus=MessageBus(workspace.db_path), tools=tools,
                      company_name=cfg.name, company_mission=cfg.mission,
                      product_brief=cfg.product_brief)
    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime,
                      roles=roles, schedule_idle_agents=False)
    asyncio.run(sched.run(max_turns=2))
    with connect(workspace.db_path) as c:
        assert c.execute("SELECT COUNT(*) AS n FROM sleep_log").fetchone()["n"] == 0


# ---- surfaces ----

def test_dream_shows_in_lifecycle_feed(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    ada = _hydrate(workspace, reg, roles, ids["Ada"])
    for i in range(10):
        ada.episodic.log("thought", f"obs {i}")
    gw = _DreamGateway("LESSON: Keep the feed human.")
    asyncio.run(SleepConsolidator(workspace, gw, min_new_entries=8)
                .consolidate(ada))
    feed = recent_events(workspace.db_path)
    dreams = [e for e in feed if e["kind"] == "dreamed"]
    assert dreams and "slept and kept 1 lesson" in dreams[0]["text"]
    assert dreams[0]["icon"] == "💤"

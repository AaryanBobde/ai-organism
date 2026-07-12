"""Smoke tests for bootstrap and restart-safety."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from ai_organism.agent.agent import Agent
from ai_organism.agent.builtin_tools import register_builtin_tools
from ai_organism.agent.runtime import Runtime
from ai_organism.agent.tools import ToolRegistry, parse_tool_calls
from ai_organism.bootstrap import write_defaults
from ai_organism.bus import MessageBus
from ai_organism.config import CompanyConfig, load_role_templates
from ai_organism.db import init_db
from ai_organism.llm import build_gateway
from ai_organism.memory import CoreMemory, EpisodicMemory
from ai_organism.org import OrgRegistry
from ai_organism.scheduler import Scheduler
from ai_organism.storage.paths import Paths


@pytest.fixture
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def test_init_creates_files(workspace: Paths) -> None:
    assert workspace.company_yaml.exists()
    assert (workspace.roles_dir / "ceo.yaml").exists()
    assert workspace.db_path.exists()


def test_role_templates_load(workspace: Paths) -> None:
    roles = load_role_templates(workspace.roles_dir)
    assert "ceo" in roles and "intern" in roles
    assert roles["ceo"].rank == 2
    assert "memory.*" in roles["ceo"].tools


def test_core_memory_caps(tmp_path: Path) -> None:
    cm = CoreMemory(tmp_path / "core.md", soft_cap=50, hard_cap=80)
    ok, _ = cm.append("hello world")
    assert ok
    ok, _ = cm.append("x" * 200)
    assert not ok


def test_episodic_fts(tmp_path: Path) -> None:
    em = EpisodicMemory(tmp_path / "ep.sqlite")
    em.log("thought", "the quick brown fox jumps", title="t1")
    em.log("thought", "lorem ipsum dolor", title="t2")
    hits = em.search("brown")
    assert any("brown" in h["body"] for h in hits)


def test_tool_call_parsing() -> None:
    text = 'preamble <tool_call>memory.core_append text="hello world"</tool_call> after'
    calls = parse_tool_calls(text)
    assert calls == [("memory.core_append", {"text": "hello world"})]


def test_tool_code_alias_parses_too() -> None:
    """Gemini models emit <tool_code> regardless of the prompt; those calls
    used to be silently dropped (the agent believed it acted) and the raw
    block leaked into the dashboard turn summary."""
    text = '<tool_code>memory.core_append text="noted"</tool_code>'
    assert parse_tool_calls(text) == [("memory.core_append", {"text": "noted"})]


def test_mismatched_tool_tags_are_not_calls() -> None:
    assert parse_tool_calls('<tool_call>task.done id=1</tool_code>') == []


def test_strip_removes_both_spellings_and_truncated_blocks() -> None:
    from ai_organism.agent.tools import strip_tool_calls
    text = ("plan first\n<tool_code>a.b x=1</tool_code>\n"
            "then <tool_call>c.d</tool_call> done\n"
            "<tool_call>truncated by max_tok")
    assert strip_tool_calls(text) == "plan first\n\nthen  done"


def test_hire_persistence_and_chart(workspace: Paths) -> None:
    reg = OrgRegistry(workspace.db_path)
    ceo = reg.hire("Ada", "ceo", 2, manager_id=None)
    cto = reg.hire("Babbage", "cto", 3, manager_id=ceo.id)
    chart = reg.chart()
    assert "Ada" in chart and "Babbage" in chart
    reg2 = OrgRegistry(workspace.db_path)
    assert reg2.get(ceo.id).name == "Ada"
    assert reg2.get(cto.id).manager_id == ceo.id


def test_full_turn_with_mock_backend(workspace: Paths) -> None:
    cfg = CompanyConfig.load(workspace.company_yaml)
    roles = load_role_templates(workspace.roles_dir)
    reg = OrgRegistry(workspace.db_path)
    bus = MessageBus(workspace.db_path)
    tools = ToolRegistry()
    register_builtin_tools(tools)

    ceo = reg.hire("Ada", "ceo", 2)
    Agent.hydrate(workspace, ceo, roles["ceo"])
    bus.send(
        sender_id=None, recipient_id=ceo.id, kind="directive",
        body="Plan how to ship a tiny demo product.", subject="Founder directive",
    )

    os.environ["AI_ORGANISM_BACKEND"] = "mock"
    gw = build_gateway("mock")
    runtime = Runtime(
        paths=workspace, gateway=gw, bus=bus, tools=tools,
        company_name=cfg.name, company_mission=cfg.mission, product_brief=cfg.product_brief,
    )
    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime, roles=roles)

    results = asyncio.run(sched.run(max_turns=2))
    assert len(results) == 2
    assert any(
        any(t["tool"] == "memory.core_append" and t["ok"] for t in r["tool_outputs"])
        for r in results
    )
    core_path = workspace.agent_dir(ceo.id) / "core_memory.md"
    assert "directive received" in core_path.read_text(encoding="utf-8")


def test_restart_preserves_identity(workspace: Paths) -> None:
    """Kill and restart: the agent resumes itself."""
    roles = load_role_templates(workspace.roles_dir)
    reg = OrgRegistry(workspace.db_path)
    ceo = reg.hire("Ada", "ceo", 2)
    a1 = Agent.hydrate(workspace, ceo, roles["ceo"])
    a1.core_memory.append("I learned something important.")
    a1.episodic.log("thought", "remembering this")

    reg2 = OrgRegistry(workspace.db_path)
    rec2 = reg2.get(ceo.id)
    assert rec2 is not None
    a2 = Agent.hydrate(workspace, rec2, roles["ceo"])
    assert "important" in a2.core_memory.read()
    assert any("remembering" in e["body"] for e in a2.episodic.recent(5))

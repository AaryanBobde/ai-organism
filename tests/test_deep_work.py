"""Deep-work turns — agents that OWN live tasks get an extended tool loop and
token budget — plus the verification-culture prompt block."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ai_organism.agent.agent import Agent
from ai_organism.agent.builtin_tools import register_builtin_tools
from ai_organism.agent.runtime import Runtime
from ai_organism.agent.tools import ToolRegistry
from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.bus import MessageBus
from ai_organism.config import load_role_templates
from ai_organism.db import init_db
from ai_organism.llm.gateway import LLMResponse
from ai_organism.org import OrgRegistry
from ai_organism.storage.paths import Paths
from ai_organism.tasks import TaskRegistry


@pytest.fixture()
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


class _ScriptedGateway:
    """Returns scripted texts (the last repeats forever), records requests."""

    def __init__(self, texts: list[str]) -> None:
        self.texts = list(texts)
        self.requests: list = []

    async def complete(self, req) -> LLMResponse:
        self.requests.append(req)
        text = self.texts.pop(0) if len(self.texts) > 1 else self.texts[0]
        return LLMResponse(text=text, prompt_tokens=10, output_tokens=5,
                           duration_ms=1, backend="scripted")


def _cfg_append(p: Paths, lines: str) -> None:
    p.company_yaml.write_text(
        p.company_yaml.read_text(encoding="utf-8").rstrip() + "\n" + lines + "\n",
        encoding="utf-8",
    )


def _seeded(p: Paths):
    reg = OrgRegistry(p.db_path)
    roles = load_role_templates(p.roles_dir)
    ids = seed_default_org(p, reg, roles)
    return reg, roles, ids


def _run_one_turn(p: Paths, reg, roles, agent_id: str, gw) -> None:
    """Build a Runtime AFTER any config edits (it snapshots at init)."""
    bus = MessageBus(p.db_path)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    runtime = Runtime(paths=p, gateway=gw, bus=bus, tools=tools,
                      company_name="X", company_mission="m", product_brief="b")
    agent = Agent.hydrate(p, reg.get(agent_id), roles["ceo"])
    asyncio.run(runtime.run_turn(agent))


TOOL_LOOP = '<tool_call>memory.core_append text="working"</tool_call>'


def test_task_owner_gets_deep_work_budget(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    ada = ids["Ada"]
    _cfg_append(workspace, "deep_work_max_steps: 6\ndeep_work_max_tokens: 1234")
    TaskRegistry(workspace.db_path).create(
        title="fix the parser", creator_id=None, owner_id=ada)

    gw = _ScriptedGateway([TOOL_LOOP])
    _run_one_turn(workspace, reg, roles, ada, gw)

    # Extended loop ran to its (configured) cap, with the bigger token budget.
    assert len(gw.requests) == 6
    assert all(r.max_tokens == 1234 for r in gw.requests)
    sys_prompt = gw.requests[0].system
    assert "# Deep work" in sys_prompt
    assert "fix the parser" in sys_prompt


def test_agent_without_tasks_keeps_small_turn(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    ada = ids["Ada"]

    gw = _ScriptedGateway([TOOL_LOOP])
    _run_one_turn(workspace, reg, roles, ada, gw)

    assert len(gw.requests) == 4  # default max_steps
    # Regular turns get 2000 tokens (not the deep-work budget): thinking
    # models spend reasoning tokens from this same cap, and 800 starved
    # replies of their tool calls.
    assert all(r.max_tokens == 2000 for r in gw.requests)
    assert "# Deep work" not in gw.requests[0].system


def test_deep_work_can_be_disabled(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    ada = ids["Ada"]
    _cfg_append(workspace, "deep_work_enabled: false")
    TaskRegistry(workspace.db_path).create(
        title="fix the parser", creator_id=None, owner_id=ada)

    gw = _ScriptedGateway([TOOL_LOOP])
    _run_one_turn(workspace, reg, roles, ada, gw)

    assert len(gw.requests) == 4
    assert all(r.max_tokens == 2000 for r in gw.requests)  # regular-turn cap
    assert "# Deep work" not in gw.requests[0].system


def test_deep_work_loop_still_exits_when_agent_stops(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    ada = ids["Ada"]
    TaskRegistry(workspace.db_path).create(
        title="quick one", creator_id=None, owner_id=ada)

    # One round of work, then no more tool calls — the deep budget is a cap,
    # not a floor.
    gw = _ScriptedGateway([TOOL_LOOP, "Done — closing out.", "Done."])
    _run_one_turn(workspace, reg, roles, ada, gw)

    assert len(gw.requests) == 2


def test_denied_tool_output_names_the_role_policy(workspace: Paths) -> None:
    """A role-allowlist denial must not read like an external auth failure.

    Regression: the bare "permission denied" made the CEO conclude GitHub
    authentication was broken and escalate, when the answer was to delegate
    to a role that holds the tool."""
    reg, roles, ids = _seeded(workspace)
    ada = ids["Ada"]  # ceo: no fs.* grant

    gw = _ScriptedGateway(['<tool_call>fs.list path=.</tool_call>', "Done."])
    _run_one_turn(workspace, reg, roles, ada, gw)

    followup = str(gw.requests[1].messages)
    assert "role policy" in followup
    assert "delegate" in followup
    assert "ceo" in followup


def test_verification_culture_block_in_prompt(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    ada = ids["Ada"]

    gw = _ScriptedGateway(["No action needed."])
    _run_one_turn(workspace, reg, roles, ada, gw)

    sys_prompt = gw.requests[0].system
    assert "# Verification culture" in sys_prompt
    assert "verify_cmd" in sys_prompt


def test_verification_culture_block_off_with_auto_verify(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    ada = ids["Ada"]
    _cfg_append(workspace, "auto_verify_enabled: false")

    gw = _ScriptedGateway(["No action needed."])
    _run_one_turn(workspace, reg, roles, ada, gw)

    assert "# Verification culture" not in gw.requests[0].system

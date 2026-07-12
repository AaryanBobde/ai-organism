"""Founder UX: control flags, replay, web dashboard."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ai_organism.agent.builtin_tools import register_builtin_tools
from ai_organism.agent.runtime import Runtime
from ai_organism.agent.tools import ToolRegistry
from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.bus import MessageBus
from ai_organism.config import load_role_templates
from ai_organism.control import ControlState
from ai_organism.db import init_db
from ai_organism.llm.gateway import LLMGateway
from mock_llm import MockBackend
from ai_organism.org import OrgRegistry
from ai_organism.scheduler import Scheduler
from ai_organism.storage.paths import Paths
from ai_organism.web.app import build_app


@pytest.fixture
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _seeded(ws: Paths):
    roles = load_role_templates(ws.roles_dir)
    reg = OrgRegistry(ws.db_path)
    name_to_id = seed_default_org(ws, reg, roles)
    return reg, name_to_id, roles


def _runtime(ws: Paths) -> tuple[Runtime, MessageBus]:
    bus = MessageBus(ws.db_path)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    gw = LLMGateway(MockBackend())
    return Runtime(
        paths=ws, gateway=gw, bus=bus, tools=tools,
        company_name="X", company_mission="m", product_brief="p",
        review_period_turns=50, max_steps=2,
    ), bus


# ---------- control state ----------

def test_control_state_pause_resume_persists(workspace: Paths) -> None:
    ctrl = ControlState(workspace.db_path)
    assert not ctrl.is_paused()
    ctrl.pause()
    assert ControlState(workspace.db_path).is_paused()
    ctrl.resume()
    assert not ControlState(workspace.db_path).is_paused()


def test_scheduler_skips_when_paused(workspace: Paths) -> None:
    reg, _, roles = _seeded(workspace)
    runtime, _ = _runtime(workspace)
    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime, roles=roles)
    ControlState(workspace.db_path).pause()
    out = asyncio.run(sched.tick())
    assert out is None  # paused -> idle, regardless of eligible agents


def test_scheduler_run_honors_shutdown(workspace: Paths) -> None:
    reg, _, roles = _seeded(workspace)
    runtime, _ = _runtime(workspace)
    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime, roles=roles)
    ControlState(workspace.db_path).request_shutdown()
    results = asyncio.run(sched.run(max_turns=10))
    assert results == []


# ---------- web dashboard ----------

def _client(ws: Paths) -> TestClient:
    return TestClient(build_app(ws))


def test_index_page_renders(workspace: Paths) -> None:
    _seeded(workspace)
    # A never-configured company is redirected into the guided setup once.
    ControlState(workspace.db_path).set("onboarding", "done")
    with _client(workspace) as c:
        r = c.get("/")
    assert r.status_code == 200
    assert "AI Organism" in r.text
    assert "Active Agents" in r.text


def test_fresh_company_lands_in_guided_setup(workspace: Paths) -> None:
    _seeded(workspace)
    with _client(workspace) as c:
        r = c.get("/", follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/welcome"
        # Opening the guide marks it "started"; "/" stops redirecting.
        assert c.get("/welcome").status_code == 200
        assert c.get("/", follow_redirects=False).status_code == 200


def test_org_page_lists_seeded_agents(workspace: Paths) -> None:
    _seeded(workspace)
    with _client(workspace) as c:
        r = c.get("/org")
    assert r.status_code == 200
    assert "Ada" in r.text
    assert "Turing" in r.text


def test_agent_page_404_for_missing(workspace: Paths) -> None:
    _seeded(workspace)
    with _client(workspace) as c:
        r = c.get("/agent/no-such-agent")
    assert r.status_code == 404


def test_agent_page_renders_for_real_agent(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    with _client(workspace) as c:
        r = c.get(f"/agent/{name_to_id['Ada']}")
    assert r.status_code == 200
    assert name_to_id["Ada"] in r.text


def test_messages_page_filters(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bus = MessageBus(workspace.db_path)
    bus.send(sender_id=None, recipient_id=name_to_id["Ada"],
             kind="directive", body="ship something", subject="x")
    with _client(workspace) as c:
        r = c.get("/messages?kind=directive")
    assert r.status_code == 200
    assert "ship something" in r.text


def test_escalations_page_lists_escalations(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bus = MessageBus(workspace.db_path)
    bus.send(sender_id=name_to_id["Ada"], recipient_id=None,
             kind="escalation", body="please clarify", subject="ESCALATION")
    with _client(workspace) as c:
        r = c.get("/escalations")
    assert r.status_code == 200
    assert "please clarify" in r.text


def test_turns_partial_renders_after_a_turn(workspace: Paths) -> None:
    reg, name_to_id, roles = _seeded(workspace)
    runtime, _ = _runtime(workspace)
    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime, roles=roles)
    asyncio.run(sched.tick())  # produce one turn
    with _client(workspace) as c:
        r = c.get("/turns.partial")
    assert r.status_code == 200
    assert "<table" in r.text


def test_control_pause_via_post(workspace: Paths) -> None:
    _seeded(workspace)
    with _client(workspace) as c:
        r = c.post("/control/pause", follow_redirects=False)
    assert r.status_code in (302, 303)
    assert ControlState(workspace.db_path).is_paused()


def test_control_directive_creates_message(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    with _client(workspace) as c:
        r = c.post("/control/directive",
                   data={"body": "hello", "to": name_to_id["Ada"]},
                   follow_redirects=False)
    assert r.status_code in (302, 303)
    msgs = MessageBus(workspace.db_path).inbox(name_to_id["Ada"])
    assert any(m["kind"] == "directive" and "hello" in m["body"] for m in msgs)


def test_audit_page_renders(workspace: Paths) -> None:
    _seeded(workspace)
    with _client(workspace) as c:
        r = c.get("/audit")
    assert r.status_code == 200
    # seed_default_org writes hire audit rows
    assert "hire" in r.text

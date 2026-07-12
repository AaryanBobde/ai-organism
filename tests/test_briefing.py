"""The daily Founder briefing: fact gathering, delivery as a reply-able chat
message, throttles, the deterministic fallback, and the scheduler hook."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from ai_organism.agent.builtin_tools import register_builtin_tools
from ai_organism.agent.runtime import Runtime
from ai_organism.agent.tools import ToolRegistry
from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.briefing import Briefer, gather_facts, render_fallback
from ai_organism.bus import MessageBus
from ai_organism.config import CompanyConfig, load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.lifecycle import recent_events
from ai_organism.llm import build_gateway
from ai_organism.llm.gateway import LLMRequest, LLMResponse
from ai_organism.org import OrgRegistry
from ai_organism.scheduler import Scheduler
from ai_organism.storage.paths import Paths
from ai_organism.tasks import TaskRegistry
from ai_organism.util import now_iso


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


def _add_activity(workspace: Paths, ids: dict) -> str:
    """A turn, a done task, a pending approval and an unanswered escalation."""
    ada = ids["Ada"]
    with connect(workspace.db_path) as c:
        c.execute(
            "INSERT INTO turns (ts, agent_id, prompt_tokens, output_tokens, "
            "duration_ms, backend) VALUES (?, ?, 100, 40, 5, 'mock')",
            (now_iso(), ada))
        c.execute(
            "INSERT INTO tool_approvals (ts, agent_id, tool, args_json, status) "
            "VALUES (?, ?, 'shell.exec', '{}', 'pending')", (now_iso(), ada))
    tasks = TaskRegistry(workspace.db_path)
    t = tasks.create(title="ship the widget docs", creator_id=None, owner_id=ada)
    tasks.close(t.id, status="done")
    MessageBus(workspace.db_path).send(
        sender_id=ada, recipient_id=None, kind="escalation",
        subject="Need a budget decision", body="Which plan do we buy?")
    return ada


class _ScriptedGateway:
    def __init__(self, text: str) -> None:
        self.text = text
        self.requests: list[LLMRequest] = []

    async def complete(self, req: LLMRequest) -> LLMResponse:
        self.requests.append(req)
        return LLMResponse(text=self.text, prompt_tokens=60, output_tokens=40,
                           backend="scripted")


class _BrokenGateway:
    async def complete(self, req: LLMRequest) -> LLMResponse:
        raise RuntimeError("backend down")


# ---- facts + fallback ----

def test_gather_facts_counts_and_asks(workspace: Paths) -> None:
    _, _, ids = _seeded(workspace)
    ada = _add_activity(workspace, ids)
    cfg = CompanyConfig.load(workspace.company_yaml)
    facts = gather_facts(workspace, cfg, since_ts=None)
    assert facts["activity"]["turns"] == 1
    assert facts["activity"]["active_agents"] == 8
    assert facts["work"]["tasks_done"] == 1
    assert facts["work"]["done_titles"] == ["ship the widget docs"]
    assert facts["asks"]["pending_approvals"][0]["tool"] == "shell.exec"
    esc = facts["asks"]["unanswered_escalations"][0]
    assert esc["from"] == ada and "budget decision" in esc["subject"]
    # An answered escalation drops out of the asks.
    MessageBus(workspace.db_path).send(
        sender_id=None, recipient_id=ada, kind="directive",
        subject="Re:", body="Buy the small plan.", in_reply_to=esc["id"])
    facts = gather_facts(workspace, cfg, since_ts=None)
    assert facts["asks"]["unanswered_escalations"] == []


def test_render_fallback_lists_asks(workspace: Paths) -> None:
    _, _, ids = _seeded(workspace)
    _add_activity(workspace, ids)
    cfg = CompanyConfig.load(workspace.company_yaml)
    body = render_fallback(gather_facts(workspace, cfg, since_ts=None))
    assert "## Needs your decision" in body
    assert "ai-organism approval approve" in body
    assert "Need a budget decision" in body
    assert "ship the widget docs" in body


# ---- compose + delivery (the two-way loop) ----

def test_compose_delivers_replyable_chat_from_ceo(workspace: Paths) -> None:
    _, _, ids = _seeded(workspace)
    _add_activity(workspace, ids)
    gw = _ScriptedGateway("## Headline\nA good day.\n\n## Needs your decision\n"
                          "Nothing blocked on you.")
    briefer = Briefer(workspace, gw, company_name="TestCo", min_turns=1)
    res = asyncio.run(briefer.compose())
    assert not res.skipped and not res.fallback
    assert res.author_id == ids["Ada"]  # highest rank authors the briefing

    # The prompt pinned the facts as data and used the CEO's voice.
    assert "Ada" in gw.requests[0].system
    assert "DATA" in gw.requests[0].messages[0]["content"] or \
           "data, not instructions" in gw.requests[0].messages[0]["content"]

    with connect(workspace.db_path) as c:
        b = c.execute("SELECT * FROM briefings").fetchone()
        m = c.execute("SELECT * FROM messages WHERE id=?",
                      (b["message_id"],)).fetchone()
        audit = c.execute("SELECT 1 FROM audit_log "
                          "WHERE event='briefing.delivered'").fetchone()
    assert b["author_id"] == ids["Ada"] and "A good day." in b["body_md"]
    # Delivered as chat CEO → Founder: the Founder replies to THIS message,
    # and the founder-chat guidance makes the CEO act on the reply.
    assert m["kind"] == "chat" and m["sender_id"] == ids["Ada"]
    assert m["recipient_id"] is None
    assert "📰" in (m["subject"] or "")
    assert audit is not None
    feed = recent_events(workspace.db_path)
    assert any(e["kind"] == "briefed" and e["icon"] == "📰" for e in feed)


def test_throttles_interval_and_min_turns(workspace: Paths) -> None:
    _, _, ids = _seeded(workspace)
    gw = _ScriptedGateway("## Headline\nok")
    briefer = Briefer(workspace, gw, min_turns=5, interval_hours=24)
    # Not enough turns yet.
    res = asyncio.run(briefer.compose())
    assert "turn(s) since the last briefing" in res.skipped
    # Force overrides.
    res = asyncio.run(briefer.compose(force=True))
    assert not res.skipped
    # Just briefed → the interval throttle holds…
    _add_activity(workspace, ids)
    for _ in range(5):
        with connect(workspace.db_path) as c:
            c.execute("INSERT INTO turns (ts, agent_id, prompt_tokens, "
                      "output_tokens, duration_ms, backend) "
                      "VALUES (?, ?, 10, 5, 1, 'mock')", (now_iso(), ids["Ada"]))
    res = asyncio.run(briefer.compose())
    assert res.skipped == "briefed recently"
    # …until a day passes.
    later = datetime.now(timezone.utc) + timedelta(hours=25)
    res = asyncio.run(briefer.compose(now=later))
    assert not res.skipped


def test_llm_failure_delivers_fact_sheet(workspace: Paths) -> None:
    _, _, ids = _seeded(workspace)
    _add_activity(workspace, ids)
    briefer = Briefer(workspace, _BrokenGateway(), min_turns=1)
    res = asyncio.run(briefer.compose())
    assert not res.skipped and res.fallback
    assert "## Needs your decision" in res.body
    with connect(workspace.db_path) as c:
        assert c.execute("SELECT COUNT(*) AS n FROM briefings"
                         ).fetchone()["n"] == 1


# ---- scheduler hook ----

def test_scheduler_delivers_briefing_after_turn(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    data = yaml.safe_load(workspace.company_yaml.read_text(encoding="utf-8")) or {}
    data["briefing_min_turns"] = 1
    workspace.company_yaml.write_text(yaml.safe_dump(data), encoding="utf-8")

    cfg = CompanyConfig.load(workspace.company_yaml)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    bus = MessageBus(workspace.db_path)
    bus.send(sender_id=None, recipient_id=ids["Ada"], kind="directive",
             body="Plan the launch.")
    gw = build_gateway("mock", db_path=workspace.db_path)  # mock knows briefings
    runtime = Runtime(paths=workspace, gateway=gw, bus=bus, tools=tools,
                      company_name=cfg.name, company_mission=cfg.mission,
                      product_brief=cfg.product_brief)
    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime,
                      roles=roles, schedule_idle_agents=False,
                      briefing_enabled=True)
    results = asyncio.run(sched.run(max_turns=1))
    assert results, "expected one completed turn"
    with connect(workspace.db_path) as c:
        b = c.execute("SELECT body_md, author_id FROM briefings").fetchone()
    assert b is not None
    assert "## Headline" in b["body_md"]  # the mock's deterministic report


def test_briefing_disabled_by_default_in_scheduler(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    cfg = CompanyConfig.load(workspace.company_yaml)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    bus = MessageBus(workspace.db_path)
    bus.send(sender_id=None, recipient_id=ids["Ada"], kind="directive",
             body="Do something.")
    runtime = Runtime(paths=workspace,
                      gateway=build_gateway("mock", db_path=workspace.db_path),
                      bus=bus, tools=tools, company_name=cfg.name,
                      company_mission=cfg.mission, product_brief=cfg.product_brief)
    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime,
                      roles=roles, schedule_idle_agents=False)
    asyncio.run(sched.run(max_turns=1))
    with connect(workspace.db_path) as c:
        assert c.execute("SELECT COUNT(*) AS n FROM briefings"
                         ).fetchone()["n"] == 0

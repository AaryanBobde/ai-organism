"""Founder ⇄ agent chat: the founder.reply tool, the runtime's chat guidance,
the /chat dashboard views, and the SSE chat events."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ai_organism.agent.builtin_tools import register_builtin_tools
from ai_organism.agent.runtime import Runtime
from ai_organism.agent.tools import ToolContext, ToolRegistry
from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.bus import MessageBus
from ai_organism.config import CompanyConfig, load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.llm.gateway import LLMResponse
from ai_organism.org import OrgRegistry
from ai_organism.scheduler import Scheduler
from ai_organism.storage.paths import Paths
from ai_organism.web.events import collect_updates, init_cursors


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
    name_to_id = seed_default_org(workspace, reg, roles)
    return reg, roles, name_to_id


def test_founder_reply_tool_sends_chat_to_founder(workspace: Paths) -> None:
    _, _, ids = _seeded(workspace)
    ada = ids["Ada"]
    reg_tools = ToolRegistry()
    register_builtin_tools(reg_tools)
    tool = reg_tools.get("founder.reply")
    assert tool is not None

    bus = MessageBus(workspace.db_path)
    ctx = ToolContext(agent_id=ada, bus=bus)
    res = asyncio.run(tool.fn(ctx, {"body": "Which platform should we target first?"}))
    assert res.ok, res.output

    with connect(workspace.db_path) as c:
        row = c.execute(
            "SELECT sender_id, recipient_id, kind, body FROM messages "
            "ORDER BY id DESC LIMIT 1").fetchone()
    assert row["kind"] == "chat"
    assert row["sender_id"] == ada
    assert row["recipient_id"] is None
    assert "platform" in row["body"]


class _ScriptedGateway:
    """Deterministic LLM stand-in: returns scripted texts, records requests."""

    def __init__(self, texts: list[str]) -> None:
        self.texts = list(texts)
        self.requests: list = []

    async def complete(self, req) -> LLMResponse:
        self.requests.append(req)
        text = self.texts.pop(0) if len(self.texts) > 1 else self.texts[0]
        return LLMResponse(text=text, prompt_tokens=10, output_tokens=5,
                           duration_ms=1, backend="scripted")


def test_founder_chat_prompts_guidance_and_agent_replies(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    ada = ids["Ada"]
    bus = MessageBus(workspace.db_path)
    bus.send(sender_id=None, recipient_id=ada, kind="chat",
             body="Should we build the mobile app first?")

    cfg = CompanyConfig.load(workspace.company_yaml)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    gw = _ScriptedGateway([
        '<tool_call>founder.reply body="Mobile first makes sense — iOS or Android?"</tool_call>',
        "Waiting for the Founder's answer.",
    ])
    runtime = Runtime(paths=workspace, gateway=gw, bus=bus, tools=tools,
                      company_name=cfg.name, company_mission=cfg.mission,
                      product_brief=cfg.product_brief)
    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime, roles=roles)
    asyncio.run(sched.run(max_turns=1))

    # The turn prompt carried the chat guidance...
    first_prompt = gw.requests[0].messages[0]["content"]
    assert "## Founder chat" in first_prompt
    assert "founder.reply" in first_prompt
    assert "Should we build the mobile app first?" in first_prompt

    # ...and the scripted clarifying question landed in the founder's thread.
    with connect(workspace.db_path) as c:
        row = c.execute(
            "SELECT sender_id, recipient_id, body FROM messages "
            "WHERE kind='chat' AND sender_id IS NOT NULL "
            "ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None
    assert row["sender_id"] == ada and row["recipient_id"] is None
    assert "iOS or Android" in row["body"]


def _client(workspace: Paths):
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    return fastapi.TestClient(build_app(workspace), raise_server_exceptions=True)


def test_chat_page_thread_and_post(workspace: Paths) -> None:
    _, _, ids = _seeded(workspace)
    ada = ids["Ada"]
    client = _client(workspace)

    # Defaults to the highest-ranked agent.
    page = client.get("/chat").text
    assert "Chat with Ada" in page

    # Founder sends; agent replies; both render, in order.
    resp = client.post("/control/chat", data={"to": ada, "body": "How is the launch going?"},
                       follow_redirects=False)
    assert resp.status_code == 303
    MessageBus(workspace.db_path).send(
        sender_id=ada, recipient_id=None, kind="chat",
        body="On track — beta ships Friday.")
    page = client.get(f"/chat?with={ada}").text
    assert "How is the launch going?" in page
    assert "beta ships Friday" in page
    assert page.index("How is the launch going?") < page.index("beta ships Friday")

    partial = client.get(f"/chat.partial?with={ada}").text
    assert "beta ships Friday" in partial

    # Directives to the same agent appear in the thread as context.
    client.post("/control/directive", data={"to": ada, "body": "Ship the beta."},
                follow_redirects=False)
    page = client.get(f"/chat?with={ada}").text
    assert "Ship the beta." in page

    assert client.get("/chat?with=not-an-agent").status_code == 404


def test_chat_rows_stream_as_sse_events(workspace: Paths) -> None:
    _, _, ids = _seeded(workspace)
    ada = ids["Ada"]
    cursors = init_cursors(workspace.db_path)

    bus = MessageBus(workspace.db_path)
    bus.send(sender_id=None, recipient_id=ada, kind="chat", body="hello Ada")
    bus.send(sender_id=ada, recipient_id=None, kind="chat", body="hello Founder")

    events, _ = collect_updates(workspace.db_path, cursors)
    chats = [d for ev, d in events if ev == "chat"]
    assert len(chats) == 2
    assert chats[0]["from_agent"] is False and chats[0]["sender"] == "Founder"
    assert chats[1]["from_agent"] is True and chats[1]["sender"] == "Ada"

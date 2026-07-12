"""Live dashboard SSE: cursor-based event collection + the /events stream."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.bus import MessageBus
from ai_organism.config import load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.org import OrgRegistry
from ai_organism.storage.paths import Paths
from ai_organism.tasks.artifacts import ArtifactStore
from ai_organism.util import write_audit
from ai_organism.web.events import (
    collect_updates,
    event_stream,
    init_cursors,
    sse_format,
)


@pytest.fixture()
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _seeded(workspace: Paths) -> dict[str, str]:
    reg = OrgRegistry(workspace.db_path)
    roles = load_role_templates(workspace.roles_dir)
    return seed_default_org(workspace, reg, roles)


def test_sse_format_framing() -> None:
    s = sse_format("deliverable", {"id": 3, "name": "plan.md"})
    assert s.startswith("event: deliverable\ndata: ")
    assert s.endswith("\n\n")
    assert '"plan.md"' in s


def test_collect_updates_sees_only_new_rows(workspace: Paths) -> None:
    ids = _seeded(workspace)
    ada, bab = ids["Ada"], ids["Babbage"]

    # Cursors initialised AFTER seeding: history must not replay.
    cursors = init_cursors(workspace.db_path)
    events, cursors = collect_updates(workspace.db_path, cursors)
    assert events == []

    # New activity of every type...
    with connect(workspace.db_path) as c:
        write_audit(c, event="hire", actor_id=None,
                    payload={"name": "Grace", "role": "engineer"})
        c.execute(
            "INSERT INTO turns (ts, agent_id, prompt_tokens, output_tokens, "
            "duration_ms, backend) VALUES ('2026-07-03T12:00:00', ?, 10, 5, 100, 'mock')",
            (ada,))
        c.execute(
            "INSERT INTO tool_approvals (ts, agent_id, tool, args_json, status) "
            "VALUES ('2026-07-03T12:00:01', ?, 'shell.exec', '{}', 'pending')",
            (bab,))
    MessageBus(workspace.db_path).send(
        sender_id=ada, recipient_id=None, kind="escalation",
        subject="Need budget", body="May I spend more tokens?")
    ws = workspace.workspace_dir(bab)
    (ws / "plan.md").write_text("the plan", encoding="utf-8")
    ArtifactStore(workspace.db_path, workspace.deliverables_dir).attach(
        task_id="tk-live", agent_id=bab, src=ws / "plan.md", rel_name="plan.md")

    events, cursors = collect_updates(workspace.db_path, cursors)
    by_type: dict[str, list[dict]] = {}
    for ev, data in events:
        by_type.setdefault(ev, []).append(data)

    assert "Grace was born" in by_type["lifecycle"][0]["text"]
    assert by_type["escalation"][0]["sender"] == "Ada"
    assert by_type["escalation"][0]["subject"] == "Need budget"
    assert by_type["deliverable"][0]["name"] == "plan.md"
    assert by_type["deliverable"][0]["agent"] == "Babbage"
    assert by_type["approval"][0]["tool"] == "shell.exec"
    assert by_type["turn"][0]["count"] == 1
    assert by_type["turn"][0]["agent"] == "Ada"

    # ...and the cursors advanced: a second poll is quiet.
    events, _ = collect_updates(workspace.db_path, cursors)
    assert events == []


def test_collect_updates_filtered_rows_do_not_replay(workspace: Paths) -> None:
    _seeded(workspace)
    cursors = init_cursors(workspace.db_path)
    # A non-escalation message and a decided approval match no filter; the
    # cursors must still move past them (no eternal re-scan).
    MessageBus(workspace.db_path).send(
        sender_id=None, recipient_id=None, kind="directive", body="do things")
    with connect(workspace.db_path) as c:
        c.execute(
            "INSERT INTO tool_approvals (ts, agent_id, tool, args_json, status) "
            "VALUES ('2026-07-03T12:00:01', (SELECT id FROM agents LIMIT 1), "
            "'x', '{}', 'approved')")
    events, cursors2 = collect_updates(workspace.db_path, cursors)
    assert events == []
    assert cursors2["messages"] > cursors["messages"]
    assert cursors2["approvals"] > cursors["approvals"]


def test_event_stream_yields_hello_then_new_events(workspace: Paths) -> None:
    ids = _seeded(workspace)

    async def run() -> list[str]:
        chunks: list[str] = []
        gen = event_stream(workspace.db_path, poll_interval=0.01, cycles=3)
        chunks.append(await anext(gen))  # hello (cursors now snapshotted)
        MessageBus(workspace.db_path).send(
            sender_id=ids["Ada"], recipient_id=None, kind="escalation",
            subject="live!", body="streamed while connected")
        async for chunk in gen:
            chunks.append(chunk)
        return chunks

    chunks = asyncio.run(run())
    assert "event: hello" in chunks[0]
    assert "retry: 4000" in chunks[0]
    joined = "".join(chunks[1:])
    assert "event: escalation" in joined
    assert "live!" in joined


def test_events_endpoint_streams_sse(workspace: Paths) -> None:
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    _seeded(workspace)
    client = fastapi.TestClient(build_app(workspace), raise_server_exceptions=True)
    resp = client.get("/events?cycles=1")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert "event: hello" in resp.text

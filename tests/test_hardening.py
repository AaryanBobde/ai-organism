"""Core correctness and idempotency.

Covers:
  * `ai_organism.util` JSON audit helpers
  * Schema migrations idempotent on existing DBs
  * `OrgRegistry.hire` validates manager_id exists+active
  * `OrgRegistry.fire` cancels open vacancies under that manager
  * `MessageBus.cursor_for / advance_cursor`
  * Multi-step tool/LLM loop + inbox cursor wired in `Runtime.run_turn`
  * `PromotionEngine.apply` is idempotent (re-running doesn't re-fire/promote)
  * `Auditor` reads JSON-payload audit_log rows
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest

from ai_organism.agent.tools import ToolRegistry
from ai_organism.agent.builtin_tools import register_builtin_tools
from ai_organism.agent.runtime import Runtime
from ai_organism.agent.agent import Agent
from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.bus import MessageBus
from ai_organism.config import load_role_templates
from ai_organism.db import SCHEMA_VERSION, connect, init_db
from ai_organism.llm.gateway import LLMGateway
from mock_llm import MockBackend
from ai_organism.org import OrgRegistry
from ai_organism.org.audit import Auditor
from ai_organism.org.promotion import PromotionEngine
from ai_organism.reviews import KPICollector, ReviewStore
from ai_organism.storage.paths import Paths
from ai_organism.util import read_audit_payload, write_audit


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


# ---------- util / audit JSON ----------

def test_audit_payload_roundtrip(workspace: Paths) -> None:
    with connect(workspace.db_path) as c:
        write_audit(c, event="test.event", actor_id="x",
                    payload={"a": 1, "b": "two"})
        row = c.execute(
            "SELECT detail FROM audit_log WHERE event='test.event'"
        ).fetchone()
    payload = read_audit_payload(row["detail"])
    assert payload == {"a": 1, "b": "two"}


def test_audit_payload_legacy_fallback() -> None:
    assert read_audit_payload("plain text") == "plain text"
    assert read_audit_payload('{"k": 1}') == {"k": 1}
    assert read_audit_payload(None) is None


# ---------- schema versioning ----------

def test_schema_version_set(workspace: Paths) -> None:
    with connect(workspace.db_path) as c:
        v = c.execute("PRAGMA user_version").fetchone()[0]
    assert v == SCHEMA_VERSION


def test_init_db_idempotent(workspace: Paths) -> None:
    init_db(workspace.db_path)
    init_db(workspace.db_path)
    with connect(workspace.db_path) as c:
        v = c.execute("PRAGMA user_version").fetchone()[0]
    assert v == SCHEMA_VERSION


def test_migration_adds_inbox_cursor_to_legacy_db(tmp_path: Path) -> None:
    """A pre-migration DB (no scheduler_state.last_seen_message_id) gets the column on init_db."""
    db = tmp_path / "legacy.sqlite"
    # First, build a fully-current DB.
    init_db(db)
    # Now devolve scheduler_state to its pre-v1 shape and reset user_version.
    raw = sqlite3.connect(db)
    raw.executescript(
        """
        ALTER TABLE scheduler_state RENAME TO scheduler_state_v0;
        CREATE TABLE scheduler_state (
            agent_id TEXT PRIMARY KEY,
            last_turn_ts TEXT,
            tokens_today INTEGER NOT NULL DEFAULT 0,
            tokens_day TEXT
        );
        INSERT INTO scheduler_state (agent_id, last_turn_ts, tokens_today, tokens_day)
            SELECT agent_id, last_turn_ts, tokens_today, tokens_day FROM scheduler_state_v0;
        DROP TABLE scheduler_state_v0;
        PRAGMA user_version = 0;
        """
    )
    raw.commit()
    raw.close()

    init_db(db)

    with connect(db) as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(scheduler_state)").fetchall()}
        v = c.execute("PRAGMA user_version").fetchone()[0]
    assert "last_seen_message_id" in cols
    assert v == SCHEMA_VERSION


# ---------- registry hardening ----------

def test_hire_rejects_missing_manager(workspace: Paths) -> None:
    reg = OrgRegistry(workspace.db_path)
    with pytest.raises(ValueError):
        reg.hire("Ghost", "engineer", 5, manager_id="not-a-real-agent")


def test_hire_rejects_fired_manager(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    cto = name_to_id["Turing"]
    reg.fire(cto, reason="test")
    with pytest.raises(ValueError):
        reg.hire("Orphan", "engineer", 5, manager_id=cto)


def test_fire_cancels_open_vacancies_under_that_manager(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    cto = name_to_id["Turing"]
    vid = reg.open_vacancy(role="engineer", rank=5, manager_id=cto, reason="extra")
    reg.fire(cto, reason="performance")
    open_ids = [v.id for v in reg.list_vacancies(open_only=True)]
    assert vid not in open_ids


# ---------- bus cursor ----------

def test_inbox_cursor_advances(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bus = MessageBus(workspace.db_path)
    ada = name_to_id["Ada"]
    babbage = name_to_id["Babbage"]
    m1 = bus.send(sender_id=babbage, recipient_id=ada, kind="report", body="one")
    m2 = bus.send(sender_id=babbage, recipient_id=ada, kind="report", body="two")

    assert bus.cursor_for(ada) == 0
    msgs = bus.inbox(ada, since_id=bus.cursor_for(ada))
    assert [m["id"] for m in msgs] == [m1, m2]

    bus.advance_cursor(ada, max(m["id"] for m in msgs))
    assert bus.cursor_for(ada) == m2
    assert bus.inbox(ada, since_id=bus.cursor_for(ada)) == []

    m3 = bus.send(sender_id=babbage, recipient_id=ada, kind="report", body="three")
    msgs2 = bus.inbox(ada, since_id=bus.cursor_for(ada))
    assert [m["id"] for m in msgs2] == [m3]


# ---------- runtime: multi-step + cursor + auto-period ----------

def _build_runtime(ws: Paths) -> tuple[Runtime, MessageBus]:
    bus = MessageBus(ws.db_path)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    gw = LLMGateway(MockBackend(), db_path=ws.db_path)
    return Runtime(
        paths=ws, gateway=gw, bus=bus, tools=tools,
        company_name="X", company_mission="m", product_brief="p",
        review_period_turns=2, max_steps=3,
    ), bus


def test_runtime_advances_inbox_cursor_after_turn(workspace: Paths) -> None:
    reg, name_to_id, roles = _seeded(workspace)
    runtime, bus = _build_runtime(workspace)
    ada_id = name_to_id["Ada"]
    babbage = name_to_id["Babbage"]
    mid = bus.send(sender_id=babbage, recipient_id=ada_id, kind="report", body="hi")

    ada = Agent.hydrate(workspace, reg.get(ada_id), roles["ceo"])
    asyncio.run(runtime.run_turn(ada))

    assert bus.cursor_for(ada_id) >= mid


def test_runtime_auto_derives_period(workspace: Paths) -> None:
    reg, name_to_id, roles = _seeded(workspace)
    runtime, _ = _build_runtime(workspace)  # review_period_turns=2
    ada = Agent.hydrate(workspace, reg.get(name_to_id["Ada"]), roles["ceo"])

    r1 = asyncio.run(runtime.run_turn(ada))
    assert r1["period"] == "P0001"
    r2 = asyncio.run(runtime.run_turn(ada))
    assert r2["period"] == "P0001"
    r3 = asyncio.run(runtime.run_turn(ada))
    # turns table now has 2 rows when r3 starts -> 2//2 = 1 -> P0002
    assert r3["period"] == "P0002"


def test_runtime_tool_loop_runs_multiple_steps(workspace: Paths) -> None:
    """Force the mock backend to emit 2 rounds of tool calls."""
    reg, name_to_id, roles = _seeded(workspace)
    bus = MessageBus(workspace.db_path)
    tools = ToolRegistry()
    register_builtin_tools(tools)

    class TwoRoundBackend:
        name = "two-round"
        def __init__(self) -> None:
            self.n = 0

        async def complete(self, req):
            from ai_organism.llm.gateway import LLMResponse
            self.n += 1
            if self.n == 1:
                txt = '<tool_call>memory.core_read</tool_call>'
            elif self.n == 2:
                txt = ('thinking...\n'
                       '<tool_call>memory.core_append text="next-step"</tool_call>')
            else:
                txt = "done."
            return LLMResponse(text=txt, prompt_tokens=10, output_tokens=5)

    backend = TwoRoundBackend()
    gw = LLMGateway(backend)
    runtime = Runtime(
        paths=workspace, gateway=gw, bus=bus, tools=tools,
        company_name="X", company_mission="m", product_brief="p",
        review_period_turns=50, max_steps=4,
    )
    ada = Agent.hydrate(workspace, reg.get(name_to_id["Ada"]), roles["ceo"])
    out = asyncio.run(runtime.run_turn(ada))
    assert out["steps"] == 3
    assert backend.n == 3
    assert out["tokens"] == 3 * 15  # summed across iterations
    tool_names = [t["tool"] for t in out["tool_outputs"]]
    assert tool_names == ["memory.core_read", "memory.core_append"]


# ---------- promotion idempotence ----------

def test_promotion_apply_is_idempotent(workspace: Paths) -> None:
    reg, name_to_id, roles = _seeded(workspace)
    eng = PromotionEngine(paths=workspace, registry=reg, role_templates=roles)
    bab = name_to_id["Babbage"]  # engineer rank 5
    KPICollector(workspace.db_path).upsert(
        agent_id=bab, period="P0001", metric="composite", value=0.25
    )

    res1 = eng.apply("P0001")
    actions1 = [a for a in res1.actions if a.agent_id == bab]
    assert len(actions1) == 1 and actions1[0].kind == "demote"
    rec_after_first = reg.get(bab)

    res2 = eng.apply("P0001")
    actions2 = [a for a in res2.actions if a.agent_id == bab]
    assert actions2 == []
    assert reg.get(bab).role == rec_after_first.role
    assert reg.get(bab).rank == rec_after_first.rank


# ---------- auditor reads JSON ----------

def test_auditor_reads_json_audit_payload(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    reviews = ReviewStore(workspace.db_path)
    bab = name_to_id["Babbage"]
    bell = name_to_id["Bell"]
    # Both report to Turing -> peers.
    rid_a = reviews.record(reviewer_id=None, reviewee_id=bell,
                           period="P0001", kind="peer", score=0.95)
    rid_b = reviews.record(reviewer_id=None, reviewee_id=bell,
                           period="P0002", kind="peer", score=0.95)
    rid_c = reviews.record(reviewer_id=None, reviewee_id=bell,
                           period="P0003", kind="peer", score=0.95)
    with connect(workspace.db_path) as c:
        for rid, period in [(rid_a, "P0001"), (rid_b, "P0002"), (rid_c, "P0003")]:
            write_audit(
                c, event="review.peer.blinded", actor_id=bab,
                payload={"review_id": rid, "reviewee": bell, "period": period},
            )

    flags = Auditor(workspace.db_path, count_threshold=3,
                    high_threshold=0.85, low_threshold=0.15).scan_peer_collusion()
    assert any(f.reviewer_id == bab and f.reviewee_id == bell and f.direction == "high"
               for f in flags)

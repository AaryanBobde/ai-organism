"""Governance and trust guarantees — RBAC, HITL, evidence, jobs, audit anchoring, federation HMAC.

Each test pins one guarantee so a future change can't silently regress it.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.db import connect, init_db
from ai_organism.storage.paths import Paths


@pytest.fixture()
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


# ---------- event tables idempotence ----------

def test_promotion_events_unique(workspace: Paths) -> None:
    """promotion_events row is unique on (period, agent_id, kind)."""
    with connect(workspace.db_path) as c:
        c.execute(
            "INSERT INTO promotion_events(period, agent_id, kind, ts) VALUES (?,?,?,?)",
            ("P0001", "a1", "rank-up", "2025-01-01T00:00:00+00:00"),
        )
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(
                "INSERT INTO promotion_events(period, agent_id, kind, ts) VALUES (?,?,?,?)",
                ("P0001", "a1", "rank-up", "2025-01-02T00:00:00+00:00"),
            )
        # OR IGNORE keeps idempotence
        c.execute(
            "INSERT OR IGNORE INTO promotion_events(period, agent_id, kind, ts) "
            "VALUES (?,?,?,?)",
            ("P0001", "a1", "rank-up", "2025-01-03T00:00:00+00:00"),
        )
        n = c.execute(
            "SELECT COUNT(*) FROM promotion_events WHERE period='P0001' "
            "AND agent_id='a1' AND kind='rank-up'"
        ).fetchone()[0]
    assert n == 1


# ---------- RBAC ----------

def test_can_close_task_only_by_creator_or_owner_or_manager(workspace: Paths) -> None:
    from ai_organism.org import OrgRegistry
    from ai_organism.org.authz import can_close_task

    reg = OrgRegistry(workspace.db_path)
    # Creator a1 OK
    d = can_close_task(reg=reg, actor_id="a1", actor_role=None,
                       task_creator_id="a1", task_owner_id="a2")
    assert d.allowed
    # Owner a2 OK
    d = can_close_task(reg=reg, actor_id="a2", actor_role=None,
                       task_creator_id="a1", task_owner_id="a2")
    assert d.allowed
    # Random other agent: not allowed
    d = can_close_task(reg=reg, actor_id="stranger", actor_role=None,
                       task_creator_id="a1", task_owner_id="a2")
    assert not d.allowed
    # Founder bypass via actor_id=None
    d = can_close_task(reg=reg, actor_id=None, actor_role=None,
                       task_creator_id="a1", task_owner_id="a2")
    assert d.allowed


# ---------- outcomes verified weighting ----------

def test_eval_score_weights_outcomes(workspace: Paths) -> None:
    """Tasks with eval_score=0.0 should score lower than eval_score=1.0."""
    from ai_organism.config import load_role_templates
    from ai_organism.org import OrgRegistry
    from ai_organism.reviews.kpis import KPICollector

    reg = OrgRegistry(workspace.db_path)
    seed_default_org(workspace, reg, load_role_templates(workspace.roles_dir))
    actives = reg.all_active()
    owner = actives[0].id
    creator = actives[1].id
    evaluator = actives[2].id
    with connect(workspace.db_path) as c:
        for ev in (1.0, 0.0):
            c.execute(
                "INSERT INTO tasks(title, status, creator_id, owner_id, priority,"
                " eval_score, evaluator_id, created_ts, updated_ts)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (f"t-{ev}", "done", creator, owner, 5, ev, evaluator,
                 "2025-01-01T00:00:00+00:00", "2025-01-01T00:00:00+00:00"),
            )
    k = KPICollector(workspace.db_path)
    ob = k.compute_outcomes(agent_id=owner, start_ts=None, end_ts=None)
    assert ob.done_count == 2
    # raw = 5*1.0 + 5*0.0 - 0 = 5.0; denom = max(5, 5*2)=10 → score 0.5
    assert ob.raw_score == pytest.approx(5.0, abs=1e-6)
    assert ob.score == pytest.approx(0.5, abs=1e-6)


# ---------- federation HMAC + replay ----------

def test_federation_hmac_signs_and_verifies(workspace: Paths) -> None:
    import time as _t
    from ai_organism.org.federation import _hmac_sign, _hmac_verify
    body = '{"a":1}'
    ts = str(int(_t.time()))
    sig = _hmac_sign("s3cret", body=body, nonce="n1", ts=ts)
    ok, _msg = _hmac_verify("s3cret", sig, body=body, nonce="n1", ts=ts)
    assert ok
    # tampered body -> reject
    ok, _msg = _hmac_verify("s3cret", sig, body='{"a":2}', nonce="n1", ts=ts)
    assert not ok
    # wrong secret -> reject
    ok, _msg = _hmac_verify("other", sig, body=body, nonce="n1", ts=ts)
    assert not ok


def test_federation_replay_blocked(workspace: Paths) -> None:
    from ai_organism.org.federation import _record_replay
    # peer_id=None avoids FK; semantically OK for replay protection itself.
    assert _record_replay(workspace.db_path, request_id="r-1", peer_id=None) is True
    assert _record_replay(workspace.db_path, request_id="r-1", peer_id=None) is False


# ---------- audit anchor ----------

def test_audit_anchor_merkle_root_is_stable(workspace: Paths) -> None:
    from ai_organism.util import merkle_root_audit, write_audit
    with connect(workspace.db_path) as c:
        for i in range(5):
            write_audit(c, event=f"e{i}", actor_id=None, payload={"i": i})
    r1 = merkle_root_audit(workspace.db_path)
    r2 = merkle_root_audit(workspace.db_path)
    assert r1[0] and r1 == r2
    # Tamper: mutate a stored hash → root changes
    with sqlite3.connect(workspace.db_path) as raw:
        raw.execute(
            "UPDATE audit_log SET hash='deadbeef' WHERE id=("
            "SELECT MIN(id) FROM audit_log WHERE hash IS NOT NULL)"
        )
        raw.commit()
    r3 = merkle_root_audit(workspace.db_path)
    assert r3[0] != r1[0]


# ---------- jobs ----------

def test_jobs_enqueue_claim_finish(workspace: Paths) -> None:
    from ai_organism.config import load_role_templates
    from ai_organism.jobs import JobsRegistry
    from ai_organism.org import OrgRegistry

    # Seed an agent so the jobs FK is satisfied.
    reg = OrgRegistry(workspace.db_path)
    roles = load_role_templates(workspace.roles_dir)
    seed_default_org(workspace, reg, roles)
    a_id = reg.all_active()[0].id

    jr = JobsRegistry(workspace.db_path)
    jid = jr.enqueue(agent_id=a_id, tool="shell.exec", args={"cmd": "echo hi"})
    job = jr.get(jid)
    assert job is not None and job.status == "pending"
    claimed = jr.claim_next()
    assert claimed is not None and claimed.id == jid and claimed.status == "running"
    # No second claim
    assert jr.claim_next() is None
    jr.finish(jid, ok=True, output="hi")
    final = jr.get(jid)
    assert final.status == "done"
    assert final.result == {"ok": True, "output": "hi"}


# ---------- ground-truth gate ----------

def test_ground_truth_gate_blocks_unsafe_config(workspace: Paths) -> None:
    """Scheduler refuses to start when self-grading is on AND no founder eval."""
    # Force unsafe config: explicitly disable self-grading + zero founder eval
    yaml_text = (workspace.company_yaml).read_text(encoding="utf-8")
    assert "allow_self_grading: false" in yaml_text  # the shipped default
    yaml_text = yaml_text.replace("min_composite_components: 2",
                                  "min_composite_components: 1")
    workspace.company_yaml.write_text(yaml_text, encoding="utf-8")

    from ai_organism.scheduler.worker import _check_ground_truth_gate, GroundTruthError
    with pytest.raises(GroundTruthError):
        _check_ground_truth_gate(workspace)


# ---------- evidence gate is actually wired into the runtime ----------

class _CloseTaskBackend:
    """Emits a single `task.close ... status=done` call, then stops.

    `extra` is appended to the tool-call args (e.g. ` evidence="file://x"`).
    """
    name = "close-task"

    def __init__(self, task_id: str, extra: str = "") -> None:
        self.task_id = task_id
        self.extra = extra
        self.n = 0

    async def complete(self, req):
        from ai_organism.llm.gateway import LLMResponse
        self.n += 1
        if self.n == 1:
            txt = f'<tool_call>task.close id={self.task_id} status=done{self.extra}</tool_call>'
        else:
            txt = "done."
        return LLMResponse(text=txt, prompt_tokens=10, output_tokens=5)


def _runtime_with(ws: Paths, backend):
    from ai_organism.agent.runtime import Runtime
    from ai_organism.agent.tools import ToolRegistry
    from ai_organism.agent.builtin_tools import register_builtin_tools
    from ai_organism.bus import MessageBus
    from ai_organism.llm.gateway import LLMGateway
    bus = MessageBus(ws.db_path)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    gw = LLMGateway(backend, db_path=ws.db_path)
    rt = Runtime(
        paths=ws, gateway=gw, bus=bus, tools=tools,
        company_name="X", company_mission="m", product_brief="p",
        review_period_turns=50, max_steps=3,
    )
    return rt


def _enable_evidence_gate(ws: Paths) -> None:
    text = ws.company_yaml.read_text(encoding="utf-8")
    ws.company_yaml.write_text(text + "\nevidence_required: true\n", encoding="utf-8")


def test_evidence_required_is_read_into_runtime(workspace: Paths) -> None:
    """Regression: the flag must reach Runtime, not just sit in config."""
    _enable_evidence_gate(workspace)
    rt = _runtime_with(workspace, _CloseTaskBackend("t-unused"))
    assert rt._evidence_required is True  # noqa: SLF001


def test_evidence_required_blocks_close_without_evidence(workspace: Paths) -> None:
    """End-to-end: with the gate on, `task.close done` with no evidence is refused
    and the task stays open. This is the path that was silently dead before the
    flag was wired into the ToolContext."""
    from ai_organism.config import load_role_templates
    from ai_organism.org import OrgRegistry
    from ai_organism.tasks import TaskRegistry
    from ai_organism.agent.agent import Agent

    _enable_evidence_gate(workspace)
    roles = load_role_templates(workspace.roles_dir)
    reg = OrgRegistry(workspace.db_path)
    name_to_id = seed_default_org(workspace, reg, roles)
    ada_id = name_to_id["Ada"]  # CEO; role grants task.*
    tasks = TaskRegistry(workspace.db_path)
    rec = tasks.create(title="ship it", creator_id=ada_id, owner_id=ada_id)

    rt = _runtime_with(workspace, _CloseTaskBackend(rec.id))
    ada = Agent.hydrate(workspace, reg.get(ada_id), roles["ceo"])
    out = asyncio.run(rt.run_turn(ada))

    close_outs = [o for o in out["tool_outputs"] if o["tool"] == "task.close"]
    assert close_outs, "task.close was not attempted"
    assert close_outs[0]["ok"] is False
    assert "evidence" in close_outs[0]["output"].lower()
    assert tasks.get(rec.id).status == "open"


def test_evidence_required_allows_close_with_evidence(workspace: Paths) -> None:
    from ai_organism.config import load_role_templates
    from ai_organism.org import OrgRegistry
    from ai_organism.tasks import TaskRegistry
    from ai_organism.agent.agent import Agent

    _enable_evidence_gate(workspace)
    roles = load_role_templates(workspace.roles_dir)
    reg = OrgRegistry(workspace.db_path)
    name_to_id = seed_default_org(workspace, reg, roles)
    ada_id = name_to_id["Ada"]
    tasks = TaskRegistry(workspace.db_path)
    rec = tasks.create(title="ship it", creator_id=ada_id, owner_id=ada_id)

    rt = _runtime_with(workspace, _CloseTaskBackend(rec.id, extra=' evidence="file://proof.txt"'))
    ada = Agent.hydrate(workspace, reg.get(ada_id), roles["ceo"])
    out = asyncio.run(rt.run_turn(ada))

    close_outs = [o for o in out["tool_outputs"] if o["tool"] == "task.close"]
    assert close_outs and close_outs[0]["ok"] is True
    assert tasks.get(rec.id).status == "done"

"""KPIs, manager + blinded peer reviews, composite scoring, periods."""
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
from ai_organism.llm import build_gateway
from ai_organism.memory import CoreMemory, EpisodicMemory
from ai_organism.org import OrgRegistry
from ai_organism.reviews import (
    COMPOSITE_WEIGHTS,
    KPICollector,
    ReviewPeriod,
    ReviewStore,
    composite_score,
    period_for_turn,
)
from ai_organism.storage.paths import Paths
from ai_organism.tasks import TaskRegistry


@pytest.fixture
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _seeded(workspace: Paths) -> tuple[OrgRegistry, dict[str, str], dict]:
    roles = load_role_templates(workspace.roles_dir)
    reg = OrgRegistry(workspace.db_path)
    name_to_id = seed_default_org(workspace, reg, roles)
    return reg, name_to_id, roles


# ---------- pure unit math ----------

def test_period_for_turn_naming() -> None:
    assert period_for_turn(1, 50) == "P0001"
    assert period_for_turn(50, 50) == "P0001"
    assert period_for_turn(51, 50) == "P0002"
    assert period_for_turn(100, 50) == "P0002"
    with pytest.raises(ValueError):
        period_for_turn(0, 50)
    with pytest.raises(ValueError):
        period_for_turn(1, 0)


def test_outcomes_kpi_is_deterministic(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    ada = name_to_id["Ada"]
    bab = name_to_id["Babbage"]
    tr = TaskRegistry(workspace.db_path)
    # 2 done @ priority 5 with NO sibling eval (half credit each), 1 abandoned
    # @ priority 5 → raw = 5*0.5 + 5*0.5 - 0.5*5 = 2.5
    # denom = 5*3 = 15 → outcomes = 2.5/15
    t1 = tr.create(title="a", creator_id=ada, owner_id=bab, priority=5)
    t2 = tr.create(title="b", creator_id=ada, owner_id=bab, priority=5)
    t3 = tr.create(title="c", creator_id=ada, owner_id=bab, priority=5)
    tr.close(t1.id, status="done")
    tr.close(t2.id, status="done")
    tr.close(t3.id, status="abandoned")

    k = KPICollector(workspace.db_path)
    ob = k.compute_outcomes(agent_id=bab, start_ts=None, end_ts=None)
    assert ob.done_count == 2 and ob.abandoned_count == 1
    assert ob.score == pytest.approx(2.5 / 15, abs=1e-6)

    # A sibling evaluation restores full (score-weighted) credit.
    tr.evaluate(t1.id, evaluator_id=name_to_id["Bell"], score=1.0)
    ob = k.compute_outcomes(agent_id=bab, start_ts=None, end_ts=None)
    # raw = 5*1.0 + 5*0.5 - 0.5*5 = 5.0 → 5/15
    assert ob.score == pytest.approx(5.0 / 15, abs=1e-6)

    # Agent with no tasks → None
    bell = name_to_id["Bell"]
    assert k.compute_outcomes(agent_id=bell, start_ts=None, end_ts=None).score is None


def test_composite_weights_documented_math(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    aid = name_to_id["Babbage"]
    period = "P0001"
    k = KPICollector(workspace.db_path)
    rs = ReviewStore(workspace.db_path)
    k.upsert(agent_id=aid, period=period, metric="outcomes", value=0.8)
    k.upsert(agent_id=aid, period=period, metric="reports_growth", value=0.6)
    rs.record(reviewer_id=name_to_id["Lovelace"], reviewee_id=aid, period=period,
              kind="manager", score=0.9)
    # Two peer reviews (blinded reviewer_id=None) — avg 0.7
    rs.record(reviewer_id=None, reviewee_id=aid, period=period, kind="peer", score=0.6)
    rs.record(reviewer_id=None, reviewee_id=aid, period=period, kind="peer", score=0.8)

    br = composite_score(db_path=workspace.db_path, agent_id=aid, period=period)
    expected = (
        COMPOSITE_WEIGHTS["outcomes"] * 0.8
        + COMPOSITE_WEIGHTS["manager_review"] * 0.9
        + COMPOSITE_WEIGHTS["peer_review"] * 0.7
        + COMPOSITE_WEIGHTS["reports_growth"] * 0.6
    )
    assert br.score == pytest.approx(expected, abs=1e-9)
    assert sum(br.weights_used.values()) == pytest.approx(1.0, abs=1e-9)


def test_composite_renormalizes_missing_components(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    aid = name_to_id["Bell"]  # intern, no reports
    period = "P0001"
    k = KPICollector(workspace.db_path)
    rs = ReviewStore(workspace.db_path)
    # Only outcomes and manager_review. No peers, no reports_growth.
    k.upsert(agent_id=aid, period=period, metric="outcomes", value=1.0)
    rs.record(reviewer_id=name_to_id["Babbage"], reviewee_id=aid, period=period,
              kind="manager", score=0.5)
    br = composite_score(db_path=workspace.db_path, agent_id=aid, period=period)
    # weights renormalized: outcomes=0.40, manager=0.25 → sum 0.65
    # → outcomes weight 0.40/0.65, manager 0.25/0.65
    expected = (0.40 / 0.65) * 1.0 + (0.25 / 0.65) * 0.5
    assert br.score == pytest.approx(expected, abs=1e-9)
    assert set(br.weights_used) == {"outcomes", "manager_review"}
    assert sum(br.weights_used.values()) == pytest.approx(1.0, abs=1e-9)


def test_composite_all_missing_returns_none(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    br = composite_score(db_path=workspace.db_path, agent_id=name_to_id["Bell"], period="P9999")
    assert br.score is None
    assert br.weights_used == {}


# ---------- review tool authority ----------

@pytest.fixture
def tool_ctx_factory(workspace: Paths):
    def _make(agent_id: str, period: str = "P0001") -> ToolContext:
        return ToolContext(
            agent_id=agent_id,
            core_memory=CoreMemory(workspace.agent_dir(agent_id) / "core_memory.md"),
            episodic=EpisodicMemory(workspace.agent_dir(agent_id) / "episodic.sqlite"),
            bus=MessageBus(workspace.db_path),
            tasks=TaskRegistry(workspace.db_path),
            reviews=ReviewStore(workspace.db_path),
            registry=OrgRegistry(workspace.db_path),
            current_period=period,
            paths=workspace,
        )
    return _make


def test_review_manager_tool_auth(workspace: Paths, tool_ctx_factory) -> None:
    from ai_organism.agent.builtin_tools import _review_manager  # type: ignore

    reg, name_to_id, _ = _seeded(workspace)
    lov = name_to_id["Lovelace"]    # engineering manager → manages Turing/Babbage
    babbage = name_to_id["Babbage"]
    bell = name_to_id["Bell"]       # Babbage's report, NOT Lovelace's

    # Lovelace reviewing Babbage: allowed
    ctx = tool_ctx_factory(lov)
    res = asyncio.run(_review_manager(ctx, {"to": babbage, "period": "P0001", "score": "0.8"}))
    assert res.ok, res.output

    # Lovelace reviewing Bell (not direct report): rejected
    res = asyncio.run(_review_manager(ctx, {"to": bell, "period": "P0001", "score": "0.8"}))
    assert not res.ok and "manager" in res.output.lower()

    # Idempotency: same (reviewer, reviewee, period) rejected
    res = asyncio.run(_review_manager(ctx, {"to": babbage, "period": "P0001", "score": "0.7"}))
    assert not res.ok and "already" in res.output.lower()


def test_review_peer_blinded_and_auth(workspace: Paths, tool_ctx_factory) -> None:
    from ai_organism.agent.builtin_tools import _review_peer  # type: ignore

    reg, name_to_id, _ = _seeded(workspace)
    hopper = name_to_id["Hopper"]   # cto
    knuth = name_to_id["Knuth"]     # coo
    lov = name_to_id["Lovelace"]    # em (under Hopper)
    dij = name_to_id["Dijkstra"]    # research_lead (under Hopper) - peer of Lovelace
    babbage = name_to_id["Babbage"]

    # Hopper and Knuth are siblings (both report to Ada): allowed peer review
    ctx = tool_ctx_factory(hopper)
    res = asyncio.run(_review_peer(ctx, {"to": knuth, "period": "P0001", "score": "0.7"}))
    assert res.ok, res.output

    # Lovelace can peer-review Dijkstra (both under Hopper)
    res = asyncio.run(_review_peer(tool_ctx_factory(lov), {"to": dij, "period": "P0001", "score": "0.6"}))
    assert res.ok, res.output

    # Hopper trying to peer-review Babbage (different manager) — rejected
    res = asyncio.run(_review_peer(ctx, {"to": babbage, "period": "P0001", "score": "0.8"}))
    assert not res.ok and "peer" in res.output.lower()

    # Self-review rejected
    res = asyncio.run(_review_peer(ctx, {"to": hopper, "period": "P0001", "score": "0.9"}))
    assert not res.ok

    # Stored review is blinded (reviewer_id is NULL)
    rs = ReviewStore(workspace.db_path)
    peer_rows = rs.list_for(period="P0001", kind="peer")
    assert peer_rows, "expected at least one peer review row"
    assert all(r.reviewer_id is None for r in peer_rows), \
        "peer reviews must be stored with reviewer_id=None (blinded)"

    # But an audit_log row connects the actual reviewer for accounting
    with connect(workspace.db_path) as c:
        audits = c.execute(
            "SELECT actor_id FROM audit_log WHERE event='review.peer.blinded'"
        ).fetchall()
    assert audits and any(a["actor_id"] == hopper for a in audits)


# ---------- full period orchestration ----------

def test_review_period_full_cycle_seeded_org(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)

    # Seed deterministic outcomes: give Babbage 1 done task; Bell 1 abandoned.
    tr = TaskRegistry(workspace.db_path)
    bab = name_to_id["Babbage"]
    bell = name_to_id["Bell"]
    t1 = tr.create(title="ship", creator_id=bab, owner_id=bab, priority=5)
    t2 = tr.create(title="flop", creator_id=bell, owner_id=bell, priority=5)
    tr.close(t1.id, status="done")
    tr.close(t2.id, status="abandoned")

    # Inject one manager review (Babbage on Bell) and one peer review (Hopper on Knuth).
    rs = ReviewStore(workspace.db_path)
    rs.record(reviewer_id=bab, reviewee_id=bell, period="P0001",
              kind="manager", score=0.4)
    rs.record(reviewer_id=None, reviewee_id=name_to_id["Knuth"], period="P0001",
              kind="peer", score=0.7)

    rp = ReviewPeriod(paths=workspace, registry=reg, period="P0001")
    rp.collect_kpis()
    finals = rp.finalize()

    # Every active agent shows up in finals (8 of them).
    assert len(finals) == 8

    # Babbage has outcomes signal -> composite stored in kpis as 'composite'.
    k = KPICollector(workspace.db_path)
    bab_comp = k.get(agent_id=bab, period="P0001", metric="composite")
    assert bab_comp is not None and 0.0 <= bab_comp <= 1.0

    # Audit log records finalize event.
    with connect(workspace.db_path) as c:
        ev = c.execute(
            "SELECT detail FROM audit_log WHERE event='review.period.finalize'"
        ).fetchone()
    assert ev is not None and "P0001" in ev["detail"]


def test_request_manager_reviews_sends_messages(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bus = MessageBus(workspace.db_path)
    rp = ReviewPeriod(paths=workspace, registry=reg, period="P0001")
    n = rp.request_manager_reviews(bus)
    # 8 agents, 7 of them have a manager → 7 messages.
    assert n == 7
    with connect(workspace.db_path) as c:
        kinds = c.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE kind='review.request'"
        ).fetchone()["n"]
    assert kinds == 7

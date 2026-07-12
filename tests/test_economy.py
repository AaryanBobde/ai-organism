"""The energy economy: ledger mechanics, bounty escrow/settlement through the
task tools, the metabolic turn debit, and starvation-driven selection."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from ai_organism.agent.builtin_tools import register_builtin_tools
from ai_organism.agent.runtime import Runtime
from ai_organism.agent.tools import ToolContext, ToolRegistry
from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.bus import MessageBus
from ai_organism.config import CompanyConfig, load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.llm import build_gateway
from ai_organism.org import OrgRegistry
from ai_organism.org.promotion import PromotionEngine
from ai_organism.organism.economy import EnergyLedger
from ai_organism.scheduler import Scheduler
from ai_organism.storage.paths import Paths
from ai_organism.tasks import TaskRegistry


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


def _enable_economy(workspace: Paths, **overrides) -> None:
    data = yaml.safe_load(workspace.company_yaml.read_text(encoding="utf-8")) or {}
    eco = {"enabled": True}
    eco.update(overrides)
    data["economy"] = eco
    workspace.company_yaml.write_text(yaml.safe_dump(data), encoding="utf-8")


# ---- ledger mechanics ----

def test_seed_then_turn_debit_with_multiplier(workspace: Paths) -> None:
    _, _, ids = _seeded(workspace)
    ada = ids["Ada"]
    ledger = EnergyLedger(workspace.db_path, seed_energy=10_000)
    # Unseen agent still shows its seed ration.
    assert ledger.balance(ada) == 10_000
    cost = ledger.charge_turn(ada, tokens=500, multiplier=12.0, turn_id=1)
    assert cost == 6_000
    assert ledger.balance(ada) == 4_000
    bals = {b.agent_id: b for b in ledger.balances()}
    assert bals[ada].burned == 6_000


def test_escrow_clamped_to_creator_balance_and_founder_mints(workspace: Paths) -> None:
    _, _, ids = _seeded(workspace)
    ada = ids["Ada"]
    ledger = EnergyLedger(workspace.db_path, seed_energy=1_000)
    # Agent creator: wants 5000, only has 1000 → clamp.
    escrowed = ledger.escrow_bounty(ada, amount=5_000, task_id="tk-x")
    assert escrowed == 1_000
    assert ledger.balance(ada) == 0
    # Founder mints: full amount, nothing debited anywhere.
    assert ledger.escrow_bounty(None, amount=5_000, task_id="tk-y") == 5_000


def test_settle_pays_owner_and_refunds_creator(workspace: Paths) -> None:
    _, _, ids = _seeded(workspace)
    ada, bob = ids["Ada"], ids["Hopper"]
    ledger = EnergyLedger(workspace.db_path, seed_energy=0)
    note = ledger.settle_task(task_id="tk-1", status="done", bounty=800,
                              owner_id=bob, creator_id=ada)
    assert "800" in note and ledger.balance(bob) == 800
    note = ledger.settle_task(task_id="tk-2", status="abandoned", bounty=300,
                              owner_id=bob, creator_id=ada)
    assert "refunded" in note and ledger.balance(ada) == 300


# ---- through the task tools ----

def _tool_ctx(workspace: Paths, agent_id: str | None, reg: OrgRegistry,
              **extra) -> ToolContext:
    return ToolContext(
        agent_id=agent_id,
        tasks=TaskRegistry(workspace.db_path),
        registry=reg,
        paths=workspace,
        role_tools=["task.*"],
        role_template=None,
        economy_enabled=True,
        economy_seed=2_000,
        **extra,
    )


def test_task_create_escrows_and_close_pays(workspace: Paths) -> None:
    reg, _, ids = _seeded(workspace)
    ada, hopper = ids["Ada"], ids["Hopper"]
    tools = ToolRegistry()
    register_builtin_tools(tools)
    create = tools.get("task.create")
    close = tools.get("task.close")

    ctx_ada = _tool_ctx(workspace, ada, reg)
    res = asyncio.run(create.fn(ctx_ada, {
        "title": "ship the landing page", "owner": hopper, "bounty": "1500"}))
    assert res.ok, res.output
    assert "escrowed" in res.output
    tid = res.output.split("created task ")[1].split(" ")[0]

    ledger = EnergyLedger(workspace.db_path, seed_energy=2_000)
    assert ledger.balance(ada) == 500          # 2000 seed − 1500 escrow
    rec = TaskRegistry(workspace.db_path).get(tid)
    assert rec.bounty == 1500

    ctx_hopper = _tool_ctx(workspace, hopper, reg)
    res = asyncio.run(close.fn(ctx_hopper, {"id": tid, "status": "done"}))
    assert res.ok, res.output
    assert "bounty 1,500" in res.output
    assert ledger.balance(hopper) == 3_500     # 2000 seed + 1500 bounty


def test_abandon_refunds_creator_escrow(workspace: Paths) -> None:
    reg, _, ids = _seeded(workspace)
    ada, hopper = ids["Ada"], ids["Hopper"]
    tools = ToolRegistry()
    register_builtin_tools(tools)
    ctx_ada = _tool_ctx(workspace, ada, reg)
    res = asyncio.run(tools.get("task.create").fn(ctx_ada, {
        "title": "doomed work", "owner": hopper, "bounty": "700"}))
    tid = res.output.split("created task ")[1].split(" ")[0]
    ledger = EnergyLedger(workspace.db_path, seed_energy=2_000)
    assert ledger.balance(ada) == 1_300
    res = asyncio.run(tools.get("task.close").fn(
        ctx_ada, {"id": tid, "status": "abandoned"}))
    assert res.ok and "refunded" in res.output
    assert ledger.balance(ada) == 2_000


def test_bounty_ignored_when_economy_disabled(workspace: Paths) -> None:
    reg, _, ids = _seeded(workspace)
    ada = ids["Ada"]
    tools = ToolRegistry()
    register_builtin_tools(tools)
    ctx = _tool_ctx(workspace, ada, reg)
    ctx.economy_enabled = False
    res = asyncio.run(tools.get("task.create").fn(ctx, {
        "title": "no economy here", "bounty": "900"}))
    assert res.ok and "economy disabled" in res.output
    tid = res.output.split("created task ")[1].split(" ")[0]
    assert TaskRegistry(workspace.db_path).get(tid).bounty == 0
    with connect(workspace.db_path) as c:
        n = c.execute("SELECT COUNT(*) AS n FROM energy_ledger").fetchone()["n"]
    assert n == 0


# ---- selection pressure ----

def test_starving_agent_becomes_fire_candidate(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    hopper = ids["Hopper"]
    ledger = EnergyLedger(workspace.db_path, seed_energy=1_000)
    # Burn Hopper deep into debt.
    ledger.charge_turn(hopper, tokens=30_000, multiplier=1.0)
    assert ledger.balance(hopper) < -10_000

    engine = PromotionEngine(paths=workspace, registry=reg,
                             role_templates=roles, economy=ledger,
                             starvation_threshold=-10_000)
    res = engine.apply("P0001")
    fired = {a.agent_id: a for a in res.actions if a.kind == "fire"}
    assert hopper in fired
    assert "starved" in fired[hopper].detail
    # Idempotent: a second apply doesn't re-fire.
    res2 = engine.apply("P0001")
    assert not [a for a in res2.actions if a.agent_id == hopper]


def test_fed_agents_are_not_candidates(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    ledger = EnergyLedger(workspace.db_path, seed_energy=1_000)
    engine = PromotionEngine(paths=workspace, registry=reg,
                             role_templates=roles, economy=ledger,
                             starvation_threshold=-10_000)
    res = engine.apply("P0001")
    assert not [a for a in res.actions if a.kind == "fire"]


# ---- end to end: a turn burns energy ----

def test_turn_debits_energy_via_scheduler(workspace: Paths) -> None:
    reg, roles, ids = _seeded(workspace)
    _enable_economy(workspace, seed_energy=50_000)
    cfg = CompanyConfig.load(workspace.company_yaml)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    bus = MessageBus(workspace.db_path)
    bus.send(sender_id=None, recipient_id=ids["Ada"], kind="directive",
             body="Kick off the sprint.")
    gw = build_gateway("mock", db_path=workspace.db_path)
    runtime = Runtime(paths=workspace, gateway=gw, bus=bus, tools=tools,
                      company_name=cfg.name, company_mission=cfg.mission,
                      product_brief=cfg.product_brief)
    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime,
                      roles=roles, schedule_idle_agents=False)
    results = asyncio.run(sched.run(max_turns=1))
    assert results
    tokens = results[0]["tokens"]
    assert tokens > 0
    with connect(workspace.db_path) as c:
        rows = c.execute(
            "SELECT reason, delta FROM energy_ledger WHERE agent_id=? ORDER BY id",
            (ids["Ada"],)).fetchall()
    assert [r["reason"] for r in rows] == ["seed", "turn"]
    assert rows[0]["delta"] == 50_000
    assert rows[1]["delta"] == -float(tokens)

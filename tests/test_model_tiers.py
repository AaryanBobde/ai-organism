"""Model tiers: config parsing, rank-band resolution, gateway routing, and
the per-turn tier record (brain size vs. energy)."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from ai_organism.agent.builtin_tools import register_builtin_tools
from ai_organism.agent.runtime import Runtime
from ai_organism.agent.tools import ToolRegistry
from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.bus import MessageBus
from ai_organism.config import CompanyConfig, load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.llm.gateway import LLMGateway, LLMRequest, LLMResponse, build_gateway
from ai_organism.llm.tiers import (
    TierSpec,
    cost_multiplier_for,
    tier_for,
    tier_specs_from_config,
)
from ai_organism.org import OrgRegistry
from ai_organism.scheduler import Scheduler
from ai_organism.storage.paths import Paths


@pytest.fixture()
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


class _FakeBackend:
    def __init__(self, name: str) -> None:
        self.name = name
        self.calls = 0

    async def complete(self, req: LLMRequest) -> LLMResponse:
        self.calls += 1
        return LLMResponse(text=f"[{self.name}]", prompt_tokens=3, output_tokens=2)


# ---- config → specs ----

def test_tier_specs_from_config_validates_and_sorts() -> None:
    cfg = CompanyConfig.model_validate({
        "model_tiers": [
            {"name": "economy", "provider": "mock", "max_rank": 10,
             "cost_multiplier": 1.0},
            {"name": "frontier", "provider": "mock", "model": "big-brain",
             "max_rank": 2, "cost_multiplier": 12.0},
            {"name": "bogus", "provider": "not-a-provider", "max_rank": 5},
            {"name": "economy", "provider": "mock", "max_rank": 7},  # dup name
        ]
    })
    specs = tier_specs_from_config(cfg)
    # Unknown provider and duplicate name are skipped; sorted by max_rank.
    assert [s.name for s in specs] == ["frontier", "economy"]
    assert specs[0].model == "big-brain"
    assert specs[0].cost_multiplier == 12.0


def test_empty_tiers_is_legacy_noop() -> None:
    assert tier_specs_from_config(CompanyConfig()) == []
    assert tier_for([], rank=1) is None
    assert cost_multiplier_for([], "anything") == 1.0


# ---- resolution ----

def test_tier_for_rank_bands_and_role_pin() -> None:
    specs = [
        TierSpec(name="frontier", provider="mock", max_rank=2, cost_multiplier=10.0),
        TierSpec(name="economy", provider="mock", max_rank=10),
    ]
    assert tier_for(specs, rank=1).name == "frontier"
    assert tier_for(specs, rank=2).name == "frontier"
    assert tier_for(specs, rank=3).name == "economy"
    # A role pin beats the rank band.
    assert tier_for(specs, rank=9, role_tier="frontier").name == "frontier"
    # A pin naming an unknown tier falls back to the rank band.
    assert tier_for(specs, rank=9, role_tier="nope").name == "economy"
    assert cost_multiplier_for(specs, "frontier") == 10.0
    assert cost_multiplier_for(specs, "") == 1.0


def test_rank_outside_every_band_uses_default() -> None:
    specs = [TierSpec(name="frontier", provider="mock", max_rank=2)]
    assert tier_for(specs, rank=5) is None


# ---- gateway routing ----

def test_gateway_routes_tiers_and_falls_back() -> None:
    default = _FakeBackend("default")
    frontier = _FakeBackend("frontier-model")

    def _boom():
        raise RuntimeError("no key for this tier")

    gw = LLMGateway(default, tier_factories={
        "frontier": lambda: frontier,
        "broken": _boom,
    })

    async def _call(tier: str) -> LLMResponse:
        return await gw.complete(LLMRequest(system="s", messages=[
            {"role": "user", "content": "u"}], tier=tier))

    r1 = asyncio.run(_call("frontier"))
    assert r1.backend == "frontier-model" and r1.tier == "frontier"
    r2 = asyncio.run(_call(""))
    assert r2.backend == "default" and r2.tier == ""
    r3 = asyncio.run(_call("unknown-tier"))
    assert r3.backend == "default" and r3.tier == ""
    # A tier whose backend can't build falls back — and doesn't retry the
    # broken factory on every call.
    r4 = asyncio.run(_call("broken"))
    assert r4.backend == "default" and r4.tier == ""
    r5 = asyncio.run(_call("broken"))
    assert r5.backend == "default"
    assert frontier.calls == 1 and default.calls == 4


def test_build_gateway_accepts_tier_specs(workspace: Paths) -> None:
    specs = [TierSpec(name="frontier", provider="mock", max_rank=2)]
    gw = build_gateway(None, db_path=workspace.db_path,
                       default_backend="mock", tier_specs=specs)
    resp = asyncio.run(gw.complete(LLMRequest(
        system="s", messages=[{"role": "user", "content": "u"}],
        tier="frontier")))
    assert resp.tier == "frontier"
    assert resp.backend == "mock"


# ---- end to end: turn records its tier ----

def _enable_tiers(workspace: Paths) -> None:
    data = yaml.safe_load(workspace.company_yaml.read_text(encoding="utf-8")) or {}
    data["model_tiers"] = [
        {"name": "frontier", "provider": "mock", "max_rank": 2,
         "cost_multiplier": 12.0},
        {"name": "economy", "provider": "mock", "max_rank": 10,
         "cost_multiplier": 1.0},
    ]
    workspace.company_yaml.write_text(yaml.safe_dump(data), encoding="utf-8")


class _RecordingGateway:
    """Accepts any request, records it, replies with plain prose."""

    def __init__(self) -> None:
        self.requests: list[LLMRequest] = []

    async def complete(self, req: LLMRequest) -> LLMResponse:
        self.requests.append(req)
        return LLMResponse(text="acknowledged.", prompt_tokens=5,
                           output_tokens=2, backend="scripted",
                           tier=req.tier)


def test_prompt_carries_cognition_block_and_request_tier(workspace: Paths) -> None:
    reg = OrgRegistry(workspace.db_path)
    roles = load_role_templates(workspace.roles_dir)
    ids = seed_default_org(workspace, reg, roles)
    _enable_tiers(workspace)

    cfg = CompanyConfig.load(workspace.company_yaml)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    bus = MessageBus(workspace.db_path)
    bus.send(sender_id=None, recipient_id=ids["Ada"], kind="directive",
             body="Plan the launch.")
    gw = _RecordingGateway()
    runtime = Runtime(paths=workspace, gateway=gw, bus=bus, tools=tools,
                      company_name=cfg.name, company_mission=cfg.mission,
                      product_brief=cfg.product_brief)
    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime,
                      roles=roles, schedule_idle_agents=False)
    asyncio.run(sched.run(max_turns=1))
    assert gw.requests, "expected an LLM call"
    req = gw.requests[0]
    assert req.tier == "frontier"
    assert "# Cognition" in req.system
    assert "'frontier' model tier" in req.system


def test_turn_records_tier_and_prompt_carries_cognition(workspace: Paths) -> None:
    reg = OrgRegistry(workspace.db_path)
    roles = load_role_templates(workspace.roles_dir)
    ids = seed_default_org(workspace, reg, roles)
    _enable_tiers(workspace)

    cfg = CompanyConfig.load(workspace.company_yaml)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    bus = MessageBus(workspace.db_path)
    bus.send(sender_id=None, recipient_id=ids["Ada"], kind="directive",
             body="Plan the launch.")
    gw = build_gateway(None, db_path=workspace.db_path, default_backend="mock",
                       tier_specs=tier_specs_from_config(cfg))
    runtime = Runtime(paths=workspace, gateway=gw, bus=bus, tools=tools,
                      company_name=cfg.name, company_mission=cfg.mission,
                      product_brief=cfg.product_brief)
    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime,
                      roles=roles, schedule_idle_agents=False)
    results = asyncio.run(sched.run(max_turns=1))
    assert results, "expected one completed turn"
    # Ada is the CEO (rank 1) → the frontier band.
    assert results[0]["agent_id"] == ids["Ada"]
    assert results[0]["tier"] == "frontier"
    with connect(workspace.db_path) as c:
        row = c.execute(
            "SELECT tier FROM turns ORDER BY id DESC LIMIT 1").fetchone()
    assert row["tier"] == "frontier"


def test_turns_table_has_tier_column(workspace: Paths) -> None:
    with connect(workspace.db_path) as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(turns)")}
    assert "tier" in cols

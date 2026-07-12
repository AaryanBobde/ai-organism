"""Regression tests for the senior-review medium findings.

  * Scheduler: unread mail (urgency) now outranks idleness (staleness is
    normalized to 0..1, no longer raw seconds).
  * Promotion: vacancies on the agent's own career track are preferred over
    older cross-role vacancies.
  * Niche growth: proposed births consume carrying-capacity headroom, so one
    period can't overshoot K.
  * Niche retirement: reports are never re-parented onto a manager fired
    earlier in the same retirement (fresh records, not a stale snapshot).
  * Population: allow_backfilled_niche_fire permits last-of-role fires (the
    default-org selection deadlock), still bounded by floor and budget.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.config import load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.org import OrgRegistry
from ai_organism.storage.paths import Paths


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
    return reg, name_to_id, roles


def _set_composite(workspace: Paths, agent_id: str, period: str, value: float) -> None:
    from ai_organism.reviews.kpis import KPICollector
    KPICollector(workspace.db_path).upsert(
        agent_id=agent_id, period=period, metric="composite", value=value)


# ---- scheduler scoring ----

def test_unread_directive_outranks_staleness(workspace: Paths) -> None:
    """An agent with fresh unread mail beats one that is merely idle longer."""
    from datetime import datetime, timedelta, timezone
    from ai_organism.agent.runtime import Runtime
    from ai_organism.agent.tools import ToolRegistry
    from ai_organism.bus import MessageBus
    from ai_organism.llm.gateway import LLMGateway
    from mock_llm import MockBackend
    from ai_organism.scheduler import Scheduler

    reg, name_to_id, roles = _seeded(workspace)
    ada, hopper = name_to_id["Ada"], name_to_id["Hopper"]
    now = datetime.now(timezone.utc)
    with connect(workspace.db_path) as c:
        # Ada ran 2 minutes ago; Hopper has been idle for a full hour.
        c.execute("UPDATE scheduler_state SET last_turn_ts=? WHERE agent_id=?",
                  ((now - timedelta(minutes=2)).isoformat(), ada))
        c.execute("UPDATE scheduler_state SET last_turn_ts=? WHERE agent_id=?",
                  ((now - timedelta(hours=1)).isoformat(), hopper))
    bus = MessageBus(workspace.db_path)
    bus.send(sender_id=None, recipient_id=ada, kind="directive",
             body="Ship it", subject="Founder directive")

    runtime = Runtime(paths=workspace, gateway=LLMGateway(MockBackend()),
                      bus=bus, tools=ToolRegistry(), company_name="X",
                      company_mission="m", product_brief="b")
    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime,
                      roles=roles)
    assert sched.pick_next() == ada


# ---- role-aware promotion ----

def test_promotion_prefers_own_track_vacancy(workspace: Paths) -> None:
    from ai_organism.org.promotion import PromotionEngine

    reg, name_to_id, roles = _seeded(workspace)
    lov = name_to_id["Lovelace"]
    # An older cross-role vacancy and a newer same-track one, both rank 4.
    cross = reg.open_vacancy(role="research_lead", rank=4, manager_id=lov,
                             reason="growth")
    track = reg.open_vacancy(role="senior_engineer", rank=4, manager_id=lov,
                             reason="growth")
    bab = name_to_id["Babbage"]  # engineer, rank 5 → track = senior_engineer
    _set_composite(workspace, bab, "P0001", 0.9)

    eng = PromotionEngine(paths=workspace, registry=reg, role_templates=roles)
    res = eng.apply("P0001")
    promo = [a for a in res.actions if a.kind == "promote" and a.agent_id == bab]
    assert len(promo) == 1
    assert promo[0].vacancy_id == track, "should prefer the career-track vacancy"
    rec = reg.get(bab)
    assert rec is not None and rec.role == "senior_engineer"
    # The cross-role vacancy is still open.
    assert any(v.id == cross for v in reg.list_vacancies(open_only=True))


# ---- niche growth headroom ----

def test_niche_growth_consumes_headroom(workspace: Paths) -> None:
    from ai_organism.organism.niche import NicheDynamics, NichePolicy
    from ai_organism.organism.population import (PopulationDynamics,
                                                 PopulationPolicy)
    from ai_organism.tasks import TaskRegistry

    reg, name_to_id, _ = _seeded(workspace)
    tr = TaskRegistry(workspace.db_path)
    # Pile backlog on two roles so both niches read "grow".
    for owner in (name_to_id["Babbage"], name_to_id["Turing"]):
        for i in range(4):
            tr.create(title=f"w{i}", creator_id=None, owner_id=owner, priority=5)

    size = len(reg.all_active())
    pop = PopulationDynamics(
        workspace.db_path,
        PopulationPolicy(enabled=True, per_capita_daily_tokens=100),
        daily_budget=(size + 1) * 100,  # capacity = size + 1 → one slot
    )
    niche = NicheDynamics(paths=workspace, registry=reg,
                          policy=NichePolicy(enabled=True), population=pop)
    grows = [a for a in niche.propose("P0001") if a.kind == "grow_role"]
    assert len(grows) == 1, "one slot of headroom must yield exactly one birth"


# ---- niche retirement re-parenting ----

def test_retire_role_never_orphans_reports_on_fired_manager(workspace: Paths) -> None:
    from ai_organism.organism.niche import NicheAction, NicheDynamics, NichePolicy

    reg, name_to_id, _ = _seeded(workspace)
    # Same-role manager chain: eng-a (manager: Lovelace) manages eng-b, who
    # manages a survivor from another role.
    lov = name_to_id["Lovelace"]
    a = reg.hire("Eng-A", "engineer", 5, manager_id=lov)
    b = reg.hire("Eng-B", "engineer", 5, manager_id=a.id)
    survivor = reg.hire("Scout", "researcher", 5, manager_id=b.id)
    # Retire every engineer (Babbage from the seed + a + b).
    niche = NicheDynamics(paths=workspace, registry=reg,
                          policy=NichePolicy(enabled=True), population=None)
    niche.apply("P0001", actions=[NicheAction(kind="retire_role",
                                              role="engineer", detail="test")])

    with connect(workspace.db_path) as c:
        fired = {r["id"] for r in c.execute(
            "SELECT id FROM agents WHERE status='fired'")}
        active = c.execute(
            "SELECT id, manager_id FROM agents WHERE status='active'"
        ).fetchall()
    assert a.id in fired and b.id in fired
    for r in active:
        assert r["manager_id"] not in fired, (
            f"active agent {r['id']} reports to fired manager {r['manager_id']}")
    fresh = reg.get(survivor.id)
    assert fresh is not None and fresh.status == "active"


# ---- backfilled niche fires ----

def test_backfilled_niche_fire_permits_last_of_role(workspace: Paths) -> None:
    from ai_organism.organism.population import (FireCandidate,
                                                 PopulationDynamics,
                                                 PopulationPolicy)

    reg, name_to_id, _ = _seeded(workspace)  # 8 agents, 1 per role
    cand = [FireCandidate(agent_id=name_to_id["Babbage"], role="engineer",
                          score=0.05)]

    guarded = PopulationDynamics(
        workspace.db_path, PopulationPolicy(enabled=True), daily_budget=0)
    res = guarded.permit_fires(cand)
    assert res.permitted == [] and len(res.denied) == 1  # legacy: protected

    renewing = PopulationDynamics(
        workspace.db_path,
        PopulationPolicy(enabled=True, allow_backfilled_niche_fire=True),
        daily_budget=0)
    res = renewing.permit_fires(cand)
    assert res.permitted == [name_to_id["Babbage"]]


def test_backfilled_fire_still_respects_floor(workspace: Paths) -> None:
    from ai_organism.organism.population import (FireCandidate,
                                                 PopulationDynamics,
                                                 PopulationPolicy)

    reg, name_to_id, _ = _seeded(workspace)
    size = len(reg.all_active())
    dyn = PopulationDynamics(
        workspace.db_path,
        PopulationPolicy(enabled=True, allow_backfilled_niche_fire=True,
                         min_population=size),  # floor == current size
        daily_budget=0)
    res = dyn.permit_fires([FireCandidate(
        agent_id=name_to_id["Babbage"], role="engineer", score=0.05)])
    assert res.permitted == []
    assert "minimum viable population" in res.denied[0].reason

"""Niche dynamics — grow species into demand, retire collapsed niches."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ai_organism.db import connect, init_db
from ai_organism.org import OrgRegistry
from ai_organism.organism.niche import NicheDynamics, NichePolicy
from ai_organism.organism.population import PopulationDynamics, PopulationPolicy
from ai_organism.storage.paths import Paths
from ai_organism.util import now_iso

NOW = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def ws(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    init_db(p.db_path)
    return p


def _agent(ws: Paths, aid: str, role: str, rank: int = 5,
           manager_id: str | None = None) -> None:
    with connect(ws.db_path) as c:
        c.execute(
            "INSERT INTO agents (id, name, role, rank, status, hire_date, manager_id) "
            "VALUES (?, ?, ?, ?, 'active', ?, ?)",
            (aid, aid, role, rank, now_iso(), manager_id),
        )


def _task(ws: Paths, owner: str, status: str, *, mins_ago: float = 1.0) -> None:
    ts = (NOW - timedelta(minutes=mins_ago)).isoformat(timespec="microseconds")
    with connect(ws.db_path) as c:
        c.execute(
            "INSERT INTO tasks (id, owner_id, title, status, created_ts, updated_ts) "
            "VALUES (?, ?, 'x', ?, ?, ?)",
            (uuid.uuid4().hex[:12], owner, status, ts, ts),
        )


def _turn(ws: Paths, aid: str, *, mins_ago: float = 1.0) -> None:
    ts = (NOW - timedelta(minutes=mins_ago)).isoformat(timespec="microseconds")
    with connect(ws.db_path) as c:
        c.execute(
            "INSERT INTO turns (ts, agent_id, backend) VALUES (?, ?, 'mock')",
            (ts, aid),
        )


def _dyn(ws: Paths, policy: NichePolicy, *, population=None) -> NicheDynamics:
    return NicheDynamics(paths=ws, registry=OrgRegistry(ws.db_path),
                         policy=policy, population=population)


# ---------------------------------------------------------------- assess
def test_assess_grow_when_backlog_outpaces_cells(ws: Paths) -> None:
    _agent(ws, "e1", "engineer")
    for _ in range(5):
        _task(ws, "e1", "open")
    dyn = _dyn(ws, NichePolicy(enabled=True, backlog_per_agent_grow=3.0,
                               min_backlog_grow=3))
    r = {x.role: x for x in dyn.assess(now=NOW)}["engineer"]
    assert r.backlog == 5 and r.agents == 1
    assert r.verdict == "grow"


def test_assess_collapse_when_idle(ws: Paths) -> None:
    _agent(ws, "r1", "researcher")
    # No tasks, no turns at all → niche collapsed.
    dyn = _dyn(ws, NichePolicy(enabled=True))
    r = {x.role: x for x in dyn.assess(now=NOW)}["researcher"]
    assert r.verdict == "collapse"


def test_assess_steady_when_active_and_clear(ws: Paths) -> None:
    _agent(ws, "e1", "engineer")
    _task(ws, "e1", "done", mins_ago=2)
    _turn(ws, "e1", mins_ago=2)
    dyn = _dyn(ws, NichePolicy(enabled=True))
    r = {x.role: x for x in dyn.assess(now=NOW)}["engineer"]
    assert r.verdict == "steady"


def test_recent_turns_keep_a_niche_alive(ws: Paths) -> None:
    _agent(ws, "r1", "researcher")
    _turn(ws, "r1", mins_ago=5)          # active recently → not collapsed
    dyn = _dyn(ws, NichePolicy(enabled=True))
    r = {x.role: x for x in dyn.assess(now=NOW)}["researcher"]
    assert r.verdict == "steady"


# ---------------------------------------------------------------- propose
def test_growth_gated_by_carrying_capacity(ws: Paths) -> None:
    _agent(ws, "e1", "engineer")
    for _ in range(5):
        _task(ws, "e1", "open")
    pol = NichePolicy(enabled=True, backlog_per_agent_grow=3.0, min_backlog_grow=3)

    # No headroom: budget sustains 1 cell, 1 alive → at capacity → no growth.
    pop_full = PopulationDynamics(
        ws.db_path, PopulationPolicy(enabled=True, per_capita_daily_tokens=1_000),
        daily_budget=1_000)
    assert _dyn(ws, pol, population=pop_full).propose("P0001", now=NOW) == []

    # Headroom: budget sustains 100 cells → growth permitted.
    pop_room = PopulationDynamics(
        ws.db_path, PopulationPolicy(enabled=True, per_capita_daily_tokens=1_000),
        daily_budget=100_000)
    acts = _dyn(ws, pol, population=pop_room).propose("P0001", now=NOW)
    assert [a.kind for a in acts] == ["grow_role"]
    assert acts[0].role == "engineer"


def test_retirement_respects_population_floor(ws: Paths) -> None:
    # Two collapsed, idle roles; floor is 3 but only 2 cells exist.
    _agent(ws, "r1", "researcher")
    _agent(ws, "m1", "marketer")
    pol = NichePolicy(enabled=True)
    pop = PopulationDynamics(ws.db_path, PopulationPolicy(enabled=True, min_population=3))
    acts = _dyn(ws, pol, population=pop).propose("P0001", now=NOW)
    # Retiring either would drop below the floor of 3 → no retirement.
    assert all(a.kind != "retire_role" for a in acts)


def test_disabled_policy_proposes_nothing(ws: Paths) -> None:
    _agent(ws, "e1", "engineer")
    for _ in range(5):
        _task(ws, "e1", "open")
    assert _dyn(ws, NichePolicy(enabled=False)).propose("P0001", now=NOW) == []


# ---------------------------------------------------------------- apply
def test_apply_grow_opens_vacancy_idempotently(ws: Paths) -> None:
    _agent(ws, "e1", "engineer", rank=5, manager_id=None)
    for _ in range(6):
        _task(ws, "e1", "open")
    reg = OrgRegistry(ws.db_path)
    dyn = NicheDynamics(paths=ws, registry=reg,
                        policy=NichePolicy(enabled=True, min_backlog_grow=3))
    applied = dyn.apply("P0001", now=NOW)
    assert [a.kind for a in applied] == ["grow_role"]
    vacs = reg.list_vacancies(open_only=True)
    assert any(v.role == "engineer" for v in vacs)
    # Re-running the same period is a no-op (evolution_events idempotence).
    assert dyn.apply("P0001", now=NOW) == []
    assert len(reg.list_vacancies(open_only=True)) == len(vacs)


def test_apply_retire_fires_idle_cells_without_backfill(ws: Paths) -> None:
    # A healthy core so the floor isn't the blocker, plus a dead niche.
    for i in range(4):
        _agent(ws, f"core{i}", "engineer")
        _turn(ws, f"core{i}", mins_ago=2)
        _task(ws, f"core{i}", "done", mins_ago=2)
    _agent(ws, "ghost", "researcher")     # idle, no work
    reg = OrgRegistry(ws.db_path)
    dyn = NicheDynamics(paths=ws, registry=reg,
                        policy=NichePolicy(enabled=True),
                        population=PopulationDynamics(
                            ws.db_path, PopulationPolicy(enabled=True, min_population=3)))
    applied = dyn.apply("P0001", now=NOW)
    kinds = {a.kind for a in applied}
    assert "retire_role" in kinds
    assert reg.get("ghost").status == "fired"
    # Retirement is extinction, not turnover → no backfill vacancy for researcher.
    assert not any(v.role == "researcher" for v in reg.list_vacancies(open_only=True))

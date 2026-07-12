"""Population dynamics — selection that can't drive the company extinct."""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.config import load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.org import OrgRegistry
from ai_organism.org.promotion import PromotionEngine
from ai_organism.organism.population import (
    FireCandidate,
    PopulationDynamics,
    PopulationPolicy,
    carrying_capacity,
)
from ai_organism.reviews import KPICollector
from ai_organism.storage.paths import Paths
from ai_organism.util import now_iso


@pytest.fixture()
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _add_agent(ws: Paths, aid: str, role: str, rank: int = 5) -> None:
    with connect(ws.db_path) as c:
        c.execute(
            "INSERT INTO agents (id, name, role, rank, status, hire_date) "
            "VALUES (?, ?, ?, ?, 'active', ?)",
            (aid, aid, role, rank, now_iso()),
        )


# ---------------------------------------------------------------------------
# carrying capacity + density-dependent mortality
# ---------------------------------------------------------------------------

def test_carrying_capacity_from_budget() -> None:
    assert carrying_capacity(100_000, 10_000) == 10
    assert carrying_capacity(0, 10_000) is None          # no budget → unbounded
    assert carrying_capacity(100_000, 0) is None          # no estimate → unknown


def test_mortality_relaxes_when_under_capacity(workspace: Paths) -> None:
    for i in range(5):
        _add_agent(workspace, f"eng{i}", "engineer")
    policy = PopulationPolicy(enabled=True, per_capita_daily_tokens=1_000,
                              max_cull_fraction=0.4, min_cull_fraction=0.0)
    # Budget sustains 50 cells but only 5 are alive → far under capacity →
    # selection relaxes, nobody is culled.
    dyn = PopulationDynamics(workspace.db_path, policy, daily_budget=50_000)
    st = dyn.snapshot()
    assert st.capacity == 50
    assert st.pressure < 0.2
    assert st.mortality_budget == 0


def test_mortality_intensifies_at_capacity(workspace: Paths) -> None:
    for i in range(10):
        _add_agent(workspace, f"eng{i}", "engineer")
    policy = PopulationPolicy(enabled=True, per_capita_daily_tokens=1_000,
                              max_cull_fraction=0.4)
    # Budget sustains 10 cells, 10 alive → at carrying capacity → full pressure.
    dyn = PopulationDynamics(workspace.db_path, policy, daily_budget=10_000)
    st = dyn.snapshot()
    assert st.capacity == 10
    assert st.pressure == pytest.approx(1.0)
    assert st.mortality_budget == 4   # floor(10 * 0.4)


def test_no_budget_means_full_selection_cap(workspace: Paths) -> None:
    for i in range(6):
        _add_agent(workspace, f"eng{i}", "engineer")
    policy = PopulationPolicy(enabled=True, max_cull_fraction=0.5)
    dyn = PopulationDynamics(workspace.db_path, policy, daily_budget=0)
    st = dyn.snapshot()
    assert st.capacity is None
    assert st.pressure == pytest.approx(1.0)   # unknown → assume crowded
    assert st.mortality_budget == 3            # floor(6 * 0.5)


# ---------------------------------------------------------------------------
# permit_fires: floor, niche, worst-first
# ---------------------------------------------------------------------------

def test_extinction_floor_is_never_breached(workspace: Paths) -> None:
    for i in range(5):
        _add_agent(workspace, f"eng{i}", "engineer")
    policy = PopulationPolicy(enabled=True, min_population=3, min_per_organ=0,
                              max_cull_fraction=1.0)
    dyn = PopulationDynamics(workspace.db_path, policy)
    cands = [FireCandidate(f"eng{i}", "engineer", 0.01 * i) for i in range(5)]
    res = dyn.permit_fires(cands)
    # 5 alive, floor 3 → at most 2 may ever be removed.
    assert len(res.permitted) == 2
    # The two *worst* (lowest score) go first.
    assert set(res.permitted) == {"eng0", "eng1"}


def test_last_of_an_organ_is_protected(workspace: Paths) -> None:
    _add_agent(workspace, "solo", "researcher")
    for i in range(4):
        _add_agent(workspace, f"eng{i}", "engineer")
    policy = PopulationPolicy(enabled=True, min_population=1, min_per_organ=1,
                              max_cull_fraction=1.0)
    dyn = PopulationDynamics(workspace.db_path, policy)
    cands = [FireCandidate("solo", "researcher", 0.0)] + [
        FireCandidate(f"eng{i}", "engineer", 0.1) for i in range(4)
    ]
    res = dyn.permit_fires(cands)
    # The lone researcher must survive (niche protection); engineers can be
    # culled down to the last one.
    assert "solo" not in res.permitted
    assert sum(1 for x in res.permitted if x.startswith("eng")) == 3
    assert any("niche" in v.reason for v in res.denied if v.agent_id == "solo")


def test_disabled_policy_permits_everything(workspace: Paths) -> None:
    for i in range(4):
        _add_agent(workspace, f"eng{i}", "engineer")
    dyn = PopulationDynamics(workspace.db_path, PopulationPolicy(enabled=False))
    cands = [FireCandidate(f"eng{i}", "engineer", 0.0) for i in range(4)]
    res = dyn.permit_fires(cands)
    assert len(res.permitted) == 4
    assert res.denied == []


# ---------------------------------------------------------------------------
# integration with the promotion engine
# ---------------------------------------------------------------------------

def _seeded(ws: Paths):
    roles = load_role_templates(ws.roles_dir)
    reg = OrgRegistry(ws.db_path)
    name_to_id = seed_default_org(ws, reg, roles)
    return reg, name_to_id, roles


def _set_composite(ws: Paths, agent_id: str, period: str, value: float) -> None:
    KPICollector(ws.db_path).upsert(
        agent_id=agent_id, period=period, metric="composite", value=value
    )


def test_guard_prevents_total_extinction(workspace: Paths) -> None:
    """A catastrophic period (everyone tanks) must not wipe the company."""
    reg, name_to_id, roles = _seeded(workspace)
    # Give one organ real depth so culling has somewhere to bite.
    extra = []
    eng_mgr = name_to_id["Lovelace"]
    for i in range(4):
        rec = reg.hire(name=f"Intern-{i}", role="intern", rank=6, manager_id=eng_mgr)
        extra.append(rec.id)

    policy = PopulationPolicy(enabled=True, min_population=3, min_per_organ=1,
                              max_cull_fraction=0.34)
    dyn = PopulationDynamics(workspace.db_path, policy, daily_budget=0)
    eng = PromotionEngine(paths=workspace, registry=reg, role_templates=roles,
                          population=dyn)

    all_ids = list(name_to_id.values()) + extra
    before = len(reg.all_active())
    # Two consecutive catastrophic periods → everyone is a fire candidate.
    for period in ("P0001", "P0002"):
        for aid in all_ids:
            _set_composite(workspace, aid, period, 0.02)
        eng.apply(period)

    after = len(reg.all_active())
    # The company survived: bounded mortality + floor + niche protection.
    assert after >= policy.min_population
    assert after < before, "selection still happened — the worst were culled"
    # Every organ still has at least one cell (no capability went extinct).
    with connect(workspace.db_path) as c:
        rows = c.execute(
            "SELECT role, COUNT(*) n FROM agents WHERE status='active' GROUP BY role"
        ).fetchall()
    assert all(r["n"] >= 1 for r in rows)


def test_without_guard_company_can_be_wiped(workspace: Paths) -> None:
    """Sanity check the guard is what saves it: legacy engine fires everyone."""
    reg, name_to_id, roles = _seeded(workspace)
    eng = PromotionEngine(paths=workspace, registry=reg, role_templates=roles)
    ids = list(name_to_id.values())
    for period in ("P0001", "P0002"):
        for aid in ids:
            _set_composite(workspace, aid, period, 0.02)
        eng.apply(period)
    # No guard → the whole org is fired across the two strike periods.
    assert len(reg.all_active()) == 0

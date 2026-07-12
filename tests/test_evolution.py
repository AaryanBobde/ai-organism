"""KPI-driven org evolution (split / merge / new role)."""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.config import load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.org import OrgRegistry
from ai_organism.org.evolution import EvolutionConfig, OrgEvolution
from ai_organism.storage.paths import Paths
from ai_organism.util import now_iso


@pytest.fixture
def ws(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _set_kpi(ws: Paths, agent_id: str, period: str,
             metric: str, value: float) -> None:
    with connect(ws.db_path) as c:
        c.execute(
            "INSERT INTO kpis (agent_id, period, metric, value) "
            "VALUES (?, ?, ?, ?)",
            (agent_id, period, metric, value),
        )


def test_disabled_by_default_returns_empty(ws: Paths) -> None:
    roles = load_role_templates(ws.roles_dir)
    reg = OrgRegistry(ws.db_path)
    seed_default_org(ws, reg, roles)
    engine = OrgEvolution(paths=ws, registry=reg)  # default: disabled
    assert engine.propose("P0001") == []
    assert engine.apply("P0001") == []


def test_split_team_proposes_and_applies(ws: Paths) -> None:
    roles = load_role_templates(ws.roles_dir)
    reg = OrgRegistry(ws.db_path)
    seed_default_org(ws, reg, roles)
    by_role = {a.role: a.id for a in reg.all_active()}
    em_id = by_role["engineering_manager"]

    # Pile 12 reports onto the EM.
    for i in range(12):
        reg.hire(name=f"Eng{i}", role="engineer", rank=2, manager_id=em_id)

    cfg = EvolutionConfig(enabled=True, max_span=7, min_span=0)
    engine = OrgEvolution(paths=ws, registry=reg, config=cfg)
    actions = engine.propose("P0001")
    splits = [a for a in actions if a.kind == "split_team" and a.target_id == em_id]
    assert splits, f"expected split for EM, got {actions}"

    applied = engine.apply("P0001", actions)
    split_applied = [a for a in applied if a.kind == "split_team"]
    assert split_applied
    assert split_applied[0].vacancy_id is not None

    # Idempotence: re-applying does nothing new.
    again = engine.apply("P0001", actions)
    assert all(a.kind != "split_team" or a.target_id != em_id for a in again)


def test_merge_team_for_low_score_lonely_manager(ws: Paths) -> None:
    roles = load_role_templates(ws.roles_dir)
    reg = OrgRegistry(ws.db_path)
    seed_default_org(ws, reg, roles)
    by_role = {a.role: a.id for a in reg.all_active()}
    # Reduce engineering_manager's reports to 0 by reassigning them up.
    em_id = by_role["engineering_manager"]
    cto_id = by_role["cto"]
    reg.reassign_reports(em_id, cto_id)

    period = "P0001"
    _set_kpi(ws, em_id, period, "composite", 0.20)
    _set_kpi(ws, em_id, period, "reports_growth", 0.0)

    cfg = EvolutionConfig(enabled=True, max_span=7, min_span=0,
                          merge_score_threshold=0.40)
    engine = OrgEvolution(paths=ws, registry=reg, config=cfg)
    actions = engine.propose(period)
    merges = [a for a in actions if a.kind == "merge_team" and a.target_id == em_id]
    assert merges, f"expected merge_team, got {actions}"

    engine.apply(period, actions)
    # After apply: EM is fired, vacancy opened.
    rec = reg.get(em_id)
    assert rec is not None and rec.status == "fired"

"""Evolution learning curve: genome fitness wiring + curve analytics + views."""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.bootstrap import (seed_default_org, seed_genesis_genomes,
                                    write_defaults)
from ai_organism.config import CompanyConfig, load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.evolution_curve import evolution_curve
from ai_organism.org import OrgRegistry
from ai_organism.organism.genome import GenomeStore
from ai_organism.reviews import ReviewPeriod
from ai_organism.storage.paths import Paths


@pytest.fixture()
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _seed(ws: Paths) -> dict[str, str]:
    roles = load_role_templates(ws.roles_dir)
    return seed_default_org(ws, OrgRegistry(ws.db_path), roles)


# ---- record_outcome (the formerly-dead fitness path) ----------------------

def test_record_outcome_seeds_then_emas(workspace: Paths) -> None:
    store = GenomeStore(workspace.db_path)
    g = store.create(role="engineer", sections={"focus": "x"}, generation=0)
    assert store.get(g.id).fitness is None
    # First outcome seeds fitness directly.
    assert store.record_outcome(g.id, 0.8) == pytest.approx(0.8)
    # Second folds in via EMA (alpha=0.4): 0.6*0.8 + 0.4*0.3 = 0.6
    assert store.record_outcome(g.id, 0.3) == pytest.approx(0.6)
    assert store.get(g.id).fitness == pytest.approx(0.6)


def test_finalize_records_genome_fitness(workspace: Paths) -> None:
    roles = load_role_templates(workspace.roles_dir)
    reg = OrgRegistry(workspace.db_path)
    ids = _seed(workspace)
    seed_genesis_genomes(workspace, roles)  # canonical gen-0 genome per role
    with connect(workspace.db_path) as c:
        for aid in ids.values():
            # Two signals: new companies do not judge anyone on just one.
            for metric in ("outcomes", "reports_growth"):
                c.execute("INSERT INTO kpis (agent_id,period,metric,value) VALUES (?,?,?,?)",
                          (aid, "P0001", metric, 0.7))
    cfg = CompanyConfig.load(workspace.company_yaml)
    ReviewPeriod(paths=workspace, registry=reg, period="P0001",
                 composite_weights=cfg.composite_weights.model_dump(),
                 min_components=cfg.min_composite_components,
                 min_outcome_tasks=cfg.min_outcome_tasks).finalize()
    with connect(workspace.db_path) as c:
        rated = c.execute(
            "SELECT COUNT(*) FROM genomes WHERE fitness IS NOT NULL"
        ).fetchone()[0]
    assert rated > 0  # finalize folded composites into genome fitness


# ---- curve analytics ------------------------------------------------------

def test_recorded_curve_detects_improvement(workspace: Paths) -> None:
    store = GenomeStore(workspace.db_path)
    for gen, fit in [(0, 0.40), (1, 0.52), (2, 0.61), (3, 0.74)]:
        g = store.create(role="engineer", sections={"focus": "x"}, generation=gen)
        store.record_outcome(g.id, fit)
    cur = evolution_curve(workspace.db_path)
    assert cur["basis"] == "recorded"
    assert cur["trend"] == "improving"
    assert cur["slope"] > 0
    assert cur["best_generation"] == 3
    assert cur["delta"] == pytest.approx(0.34, abs=1e-6)
    assert [p["generation"] for p in cur["points"]] == [0, 1, 2, 3]


def test_declining_curve(workspace: Paths) -> None:
    store = GenomeStore(workspace.db_path)
    for gen, fit in [(0, 0.8), (1, 0.5), (2, 0.3)]:
        g = store.create(role="x", sections={"focus": "x"}, generation=gen)
        store.record_outcome(g.id, fit)
    cur = evolution_curve(workspace.db_path)
    assert cur["trend"] == "declining"
    assert cur["slope"] < 0


def test_projected_basis_when_no_recorded_fitness(workspace: Paths) -> None:
    ids = _seed(workspace)
    store = GenomeStore(workspace.db_path)
    # Two engineer genomes, gen 0 and gen 1, both active, NO recorded fitness.
    store.create(role="engineer", sections={"focus": "x"}, generation=0)
    store.create(role="engineer", sections={"focus": "x"}, generation=1)
    # An engineer agent with a composite → projects onto effective gen 1 (canonical).
    eng = None
    with connect(workspace.db_path) as c:
        row = c.execute("SELECT id FROM agents WHERE role='engineer' LIMIT 1").fetchone()
        eng = row["id"] if row else next(iter(ids.values()))
        c.execute("INSERT INTO kpis (agent_id,period,metric,value) VALUES (?,?,?,?)",
                  (eng, "P0001", "composite", 0.66))
    cur = evolution_curve(workspace.db_path)
    assert cur["basis"] == "projected"
    rated = {p["generation"]: p["mean_fitness"] for p in cur["points"]
             if p["mean_fitness"] is not None}
    assert rated.get(1) == pytest.approx(0.66)


def test_empty_db_curve(workspace: Paths) -> None:
    cur = evolution_curve(workspace.db_path)
    assert cur["basis"] == "empty"
    assert cur["trend"] == "insufficient"
    assert cur["points"] == []


# ---- dashboard surfaces ---------------------------------------------------

def test_evolution_page_and_api(workspace: Paths) -> None:
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from ai_organism.web.app import build_app
    _seed(workspace)
    store = GenomeStore(workspace.db_path)
    for gen, fit in [(0, 0.4), (1, 0.55), (2, 0.7)]:
        g = store.create(role="engineer", sections={"focus": "x"}, generation=gen)
        store.record_outcome(g.id, fit)
    client = TestClient(build_app(workspace), raise_server_exceptions=True)
    page = client.get("/evolution")
    assert page.status_code == 200
    assert "evo-chart" in page.text
    assert "Improving" in page.text
    assert ">Evolution<" in client.get("/").text  # nav link
    api = client.get("/api/v1/evolution").json()
    assert api["trend"] == "improving" and api["basis"] == "recorded"

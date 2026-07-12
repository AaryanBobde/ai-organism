"""Genome phylogeny: lineage forest data + the /lineage view."""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.bootstrap import write_defaults
from ai_organism.db import init_db
from ai_organism.organism.genome import GenomeStore
from ai_organism.phylogeny import phylogeny
from ai_organism.storage.paths import Paths


@pytest.fixture()
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _family(ws: Paths) -> GenomeStore:
    s = GenomeStore(ws.db_path)
    g0 = s.create(role="engineer", sections={"focus": "x"}, generation=0)
    g1 = s.create(role="engineer", sections={"focus": "x"}, generation=1, parent_a=g0.id)
    g2 = s.create(role="engineer", sections={"focus": "x"}, generation=1, parent_a=g0.id)
    s.create(role="engineer", sections={"focus": "x"}, generation=2,
             parent_a=g1.id, parent_b=g2.id)
    s.record_outcome(g0.id, 0.45)
    s.record_outcome(g1.id, 0.7)
    return s


def test_phylogeny_nodes_edges_and_generations(workspace: Paths) -> None:
    _family(workspace)
    ph = phylogeny(workspace.db_path)
    assert ph["total"] == 4
    assert ph["generations"] == [0, 1, 2]
    assert ph["counts"] == {0: 1, 1: 2, 2: 1}
    # gen-2 child has two crossover parents → two edges; the two gen-1 children
    # each have one parent → 4 lineage edges total.
    assert len(ph["edges"]) == 4
    kinds = {e["kind"] for e in ph["edges"]}
    assert kinds <= {"crossover_a", "crossover_b"}


def test_phylogeny_health_from_fitness(workspace: Paths) -> None:
    s = GenomeStore(workspace.db_path)
    g = s.create(role="x", sections={"focus": "x"}, generation=0)
    s.record_outcome(g.id, 0.9)
    node = next(n for n in phylogeny(workspace.db_path)["nodes"] if n["id"] == g.id)
    assert node["health"] == "good"
    assert node["fitness"] == pytest.approx(0.9)


def test_empty_phylogeny(workspace: Paths) -> None:
    ph = phylogeny(workspace.db_path)
    assert ph["total"] == 0
    assert ph["nodes"] == [] and ph["edges"] == []


def test_lineage_page_and_api(workspace: Paths) -> None:
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from ai_organism.web.app import build_app
    _family(workspace)
    client = TestClient(build_app(workspace), raise_server_exceptions=True)
    page = client.get("/lineage")
    assert page.status_code == 200
    assert "lineage-svg" in page.text
    assert "lin-draw" in page.text  # the cinematic edge draw-in animation
    assert ">Lineage<" in client.get("/").text  # nav link
    api = client.get("/api/v1/phylogeny").json()
    assert api["total"] == 4 and api["generations"] == [0, 1, 2]


def test_lineage_empty_state_renders(workspace: Paths) -> None:
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from ai_organism.web.app import build_app
    client = TestClient(build_app(workspace), raise_server_exceptions=True)
    page = client.get("/lineage")
    assert page.status_code == 200
    assert "No lineage yet" in page.text

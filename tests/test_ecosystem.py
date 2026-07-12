"""The dashboard Ecosystem view — population dynamics · niches · diversity."""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.demo import build_demo
from ai_organism.storage.paths import Paths


@pytest.fixture()
def demo_ws(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    build_demo(p, generations=3)
    return p


def _client(ws: Paths):
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    return fastapi.TestClient(build_app(ws), raise_server_exceptions=False)


def test_ecosystem_api_shape(demo_ws: Paths) -> None:
    r = _client(demo_ws).get("/api/v1/ecosystem")
    assert r.status_code == 200
    data = r.json()
    assert {"population", "niches", "diversity", "enforced"} <= set(data)
    pop = data["population"]
    assert {"size", "capacity", "floor", "pressure", "mortality_budget"} <= set(pop)
    assert pop["size"] > 0
    # The demo evolved several roles → some have a multi-genome pool.
    assert any(d["genomes"] > 1 for d in data["diversity"])
    # Every niche carries a verdict.
    assert all(n["verdict"] in ("grow", "steady", "collapse") for n in data["niches"])


def test_ecosystem_page_renders(demo_ws: Paths) -> None:
    r = _client(demo_ws).get("/ecosystem")
    assert r.status_code == 200
    body = r.text
    assert "Ecosystem" in body
    assert "Carrying capacity" in body
    assert "Niches" in body
    assert "adaptive mutation" in body


def test_ecosystem_nav_link_present(demo_ws: Paths) -> None:
    # The nav link is in base.html, so any page should expose it.
    r = _client(demo_ws).get("/")
    assert r.status_code == 200
    assert 'href="/ecosystem"' in r.text

"""The demo builder: a populated, thriving, evolved organism in one call."""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.db import connect
from ai_organism.demo import build_demo
from ai_organism.evolution_curve import evolution_curve
from ai_organism.phylogeny import phylogeny
from ai_organism.storage.paths import Paths
from ai_organism.vitals import compute_vitals, vitals_series


def _count(db, table: str) -> int:
    with connect(db) as c:
        return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_build_demo_populates_everything(tmp_path: Path) -> None:
    p = Paths(root=tmp_path)
    s = build_demo(p, generations=4)
    assert s.agents == 8
    assert s.generations == 4
    # Every surface has data.
    assert _count(p.db_path, "genomes") > 8
    assert _count(p.db_path, "genome_lineage") > 0
    assert _count(p.db_path, "kpis") > 0
    assert _count(p.db_path, "turns") > 0
    assert _count(p.db_path, "messages") > 0
    assert _count(p.db_path, "tasks") > 0
    assert _count(p.db_path, "vitals_snapshots") == s.snapshots > 0


def test_demo_organism_is_thriving(tmp_path: Path) -> None:
    p = Paths(root=tmp_path)
    build_demo(p, generations=4)
    v = compute_vitals(p.db_path)
    assert v.state == "thriving"
    assert v.vitality >= 75
    assert v.alive  # recent turns → has a pulse


def test_demo_evolution_curve_improves(tmp_path: Path) -> None:
    p = Paths(root=tmp_path)
    build_demo(p, generations=4)
    cur = evolution_curve(p.db_path)
    assert cur["basis"] == "recorded"
    assert cur["trend"] == "improving"
    assert cur["latest_generation"] == 4


def test_demo_has_multigeneration_lineage(tmp_path: Path) -> None:
    p = Paths(root=tmp_path)
    build_demo(p, generations=4)
    ph = phylogeny(p.db_path)
    assert ph["generations"] == [0, 1, 2, 3, 4]
    assert len(ph["edges"]) > 0
    assert len(vitals_series(p.db_path, limit=100)) > 10


def test_demo_writes_lifecycle_events(tmp_path: Path) -> None:
    p = Paths(root=tmp_path)
    build_demo(p, generations=3)
    from ai_organism.lifecycle import recent_events
    kinds = {e["kind"] for e in recent_events(p.db_path, limit=80)}
    # births from hiring, evolutions from breeding, plus the scripted drama.
    assert "born" in kinds
    assert "evolved" in kinds
    assert "fired" in kinds and "promoted" in kinds


def test_demo_refuses_to_clobber_real_company(tmp_path: Path) -> None:
    p = Paths(root=tmp_path)
    # First build marks the DB as demo; a second call is allowed (idempotent-ish).
    build_demo(p, generations=2)
    build_demo(p, generations=2)  # no raise — it's a demo DB
    # Simulate a *real* company: clear the demo marker.
    with connect(p.db_path) as c:
        c.execute("DELETE FROM runtime_state WHERE key='demo'")
    with pytest.raises(RuntimeError):
        build_demo(p, generations=2)
    # …unless reset is explicit.
    build_demo(p, generations=2, reset=True)


def test_demo_is_deterministic(tmp_path: Path) -> None:
    p1, p2 = Paths(root=tmp_path / "a"), Paths(root=tmp_path / "b")
    build_demo(p1, generations=3, seed=42)
    build_demo(p2, generations=3, seed=42)
    assert evolution_curve(p1.db_path)["points"] == evolution_curve(p2.db_path)["points"]

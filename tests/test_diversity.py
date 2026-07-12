"""Genetic diversity sensor + adaptive mutation controller."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ai_organism.db import connect, init_db
from ai_organism.organism.config import OrganismConfig
from ai_organism.organism.diversity import (
    adaptive_mutation,
    fitness_stagnating,
    genome_diversity,
    jaccard_distance,
)
from ai_organism.organism.engine import Organism
from ai_organism.organism.genome import GenomeStore
from ai_organism.storage.paths import Paths


@pytest.fixture()
def ws(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    init_db(p.db_path)
    return p


def _add_genome(ws: Paths, role: str, generation: int, items: list[str],
                fitness: float | None = None) -> int:
    sections = {"principles": items, "heuristics": [], "antipatterns": [],
                "focus": "", "tone": ""}
    from ai_organism.util import now_iso
    with connect(ws.db_path) as c:
        cur = c.execute(
            "INSERT INTO genomes (role, generation, created_ts, sections_json, "
            "system_prompt, fitness, status) VALUES (?,?,?,?,?,?, 'active')",
            (role, generation, now_iso(), json.dumps(sections), "x", fitness),
        )
        return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# primitives
# ---------------------------------------------------------------------------

def test_jaccard_distance() -> None:
    assert jaccard_distance([], []) == 0.0
    assert jaccard_distance(["a", "b"], ["a", "b"]) == 0.0
    assert jaccard_distance(["a", "b"], ["c", "d"]) == 1.0
    assert jaccard_distance(["a", "b"], ["a", "c"]) == pytest.approx(2 / 3)


def test_diversity_clones_are_zero(ws: Paths) -> None:
    for g in range(3):
        _add_genome(ws, "engineer", g, ["ship small", "verify first"])
    dr = genome_diversity(ws.db_path, "engineer")
    assert dr.genomes == 3
    assert dr.diversity == pytest.approx(0.0)   # identical doctrine → converged


def test_diversity_disjoint_is_high(ws: Paths) -> None:
    _add_genome(ws, "engineer", 0, ["a", "b"])
    _add_genome(ws, "engineer", 1, ["c", "d"])
    _add_genome(ws, "engineer", 2, ["e", "f"])
    dr = genome_diversity(ws.db_path, "engineer")
    assert dr.diversity == pytest.approx(1.0)


def test_single_lineage_reads_converged(ws: Paths) -> None:
    _add_genome(ws, "engineer", 0, ["a", "b"])
    assert genome_diversity(ws.db_path, "engineer").diversity == 0.0


# ---------------------------------------------------------------------------
# stagnation
# ---------------------------------------------------------------------------

def test_fitness_stagnating_detects_plateau(ws: Paths) -> None:
    _add_genome(ws, "engineer", 0, ["a"], fitness=0.50)
    _add_genome(ws, "engineer", 1, ["a"], fitness=0.505)
    _add_genome(ws, "engineer", 2, ["a"], fitness=0.50)
    assert fitness_stagnating(ws.db_path, "engineer") is True


def test_fitness_not_stagnating_when_climbing(ws: Paths) -> None:
    _add_genome(ws, "engineer", 0, ["a"], fitness=0.40)
    _add_genome(ws, "engineer", 1, ["a"], fitness=0.55)
    _add_genome(ws, "engineer", 2, ["a"], fitness=0.72)
    assert fitness_stagnating(ws.db_path, "engineer") is False


# ---------------------------------------------------------------------------
# controller
# ---------------------------------------------------------------------------

def test_adaptive_mutation_explores_when_converged() -> None:
    prob, strength = adaptive_mutation(0.0, base=0.7, target=0.5, gain=0.6)
    assert prob > 0.7        # converged → push exploration up
    assert strength > 0.0


def test_adaptive_mutation_exploits_when_diverse() -> None:
    prob, strength = adaptive_mutation(0.9, base=0.7, target=0.5, gain=0.6)
    assert prob < 0.7        # plenty of variety → settle down
    assert strength == 0.0


def test_adaptive_mutation_respects_clamp() -> None:
    prob, _ = adaptive_mutation(0.0, base=0.9, lo=0.2, hi=0.85,
                                target=0.5, gain=2.0, stagnating=True,
                                stagnation_boost=0.5)
    assert prob == 0.85
    prob2, _ = adaptive_mutation(1.0, base=0.3, lo=0.25, hi=0.95,
                                 target=0.5, gain=2.0)
    assert prob2 == 0.25


def test_stagnation_raises_mutation() -> None:
    calm, _ = adaptive_mutation(0.5, base=0.5, target=0.5, stagnating=False)
    boosted, _ = adaptive_mutation(0.5, base=0.5, target=0.5, stagnating=True,
                                   stagnation_boost=0.2)
    assert boosted > calm


# ---------------------------------------------------------------------------
# integration: the breeder uses higher mutation on a converged pool
# ---------------------------------------------------------------------------

def test_breeder_raises_mutation_on_converged_pool(ws: Paths) -> None:
    store = GenomeStore(ws.db_path)
    # Seed a converged pool: several identical genomes for the role.
    base = store.seed_genesis("engineer")
    for _ in range(3):
        store.create(role="engineer", sections=base.sections,
                     generation=base.generation + 1, parent_a=base.id)

    captured: dict[str, float] = {}
    import ai_organism.organism.engine as eng_mod
    real_mutate = eng_mod.mutate

    def _spy(sections, **kw):
        captured["mutation_prob"] = kw.get("mutation_prob")
        captured["strength"] = kw.get("strength")
        return real_mutate(sections, **kw)

    eng_mod.mutate = _spy
    try:
        org = Organism(paths=ws, config=OrganismConfig(
            enabled=True, adaptive_mutation=True, mutation_prob=0.5))
        child = org.breed_for_role(role="engineer", period="P0002", key="t")
    finally:
        eng_mod.mutate = real_mutate

    assert child is not None
    # Converged pool (diversity ~0) → controller pushed mutation above baseline.
    assert captured["mutation_prob"] > 0.5
    assert captured["strength"] > 0.0

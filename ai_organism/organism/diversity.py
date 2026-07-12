"""Genetic diversity + adaptive mutation — keep the gene pool from collapsing.

Selection *consumes* diversity. Every generation the elites breed and the pool
drifts toward them; left alone, a role's genomes become near-clones and
evolution stalls on a local optimum — lots of breeding, no improvement. Real
evolutionary search answers this with **adaptive mutation**: when a population
converges (or its fitness plateaus), the mutation rate rises to explore; when it
is diverse and still climbing, the rate falls to exploit what works.

This module is the diversity sensor + controller:

* :func:`genome_diversity` — how varied a role's recent genomes are, as the mean
  pairwise Jaccard distance over their doctrine items (0 = clones, 1 = disjoint).
* :func:`fitness_stagnating` — has the role's mean fitness stopped improving?
* :func:`adaptive_mutation` — fold both into an effective mutation probability
  *and* strength for the next breed.

Pure reads; deterministic; no LLM. The breeder (``engine.breed_for_role``) calls
these to pick the mutation pressure for each child.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
from typing import Iterable

from ..db import connect

# How many of a role's most-recent genomes define its current "gene pool".
_POOL_LIMIT = 8
# How many recent generations to look across when checking for a fitness plateau.
_STAGNATION_LOOKBACK = 3


@dataclass
class DiversityReading:
    role: str
    genomes: int          # how many genomes were compared
    diversity: float      # mean pairwise Jaccard distance, 0..1
    note: str = ""

    def to_dict(self) -> dict:
        return {"role": self.role, "genomes": self.genomes,
                "diversity": round(self.diversity, 4), "note": self.note}


def _doctrine_items(sections: dict) -> frozenset[str]:
    """The heritable 'alleles' of a genome: its doctrine list items, normalized."""
    items: set[str] = set()
    for k in ("principles", "heuristics", "antipatterns"):
        v = sections.get(k)
        if isinstance(v, list):
            for x in v:
                s = str(x).strip()
                if s:
                    items.add(s)
    return frozenset(items)


def jaccard_distance(a: Iterable[str], b: Iterable[str]) -> float:
    """1 − |a∩b| / |a∪b|. Two empty sets are 'identical' → distance 0."""
    sa, sb = set(a), set(b)
    union = sa | sb
    if not union:
        return 0.0
    return 1.0 - len(sa & sb) / len(union)


def _recent_genome_sections(db_path: Path, role: str, *, limit: int) -> list[dict]:
    with connect(Path(db_path)) as c:
        rows = c.execute(
            "SELECT sections_json FROM genomes WHERE role=? "
            "ORDER BY generation DESC, id DESC LIMIT ?",
            (role, int(limit)),
        ).fetchall()
    out: list[dict] = []
    for r in rows:
        try:
            out.append(json.loads(r["sections_json"]))
        except (json.JSONDecodeError, TypeError):
            continue
    return out


def genome_diversity(
    db_path: Path | str, role: str, *, limit: int = _POOL_LIMIT
) -> DiversityReading:
    """Mean pairwise Jaccard distance over a role's recent genomes.

    A single genome (or none) reads as ``0.0`` — a one-lineage pool is, by
    definition, converged — which correctly pushes mutation up.
    """
    sections = _recent_genome_sections(Path(db_path), role, limit=limit)
    n = len(sections)
    if n < 2:
        return DiversityReading(role, n, 0.0,
                                note="single lineage" if n == 1 else "no genomes")
    item_sets = [_doctrine_items(s) for s in sections]
    dists = [jaccard_distance(a, b) for a, b in combinations(item_sets, 2)]
    diversity = sum(dists) / len(dists) if dists else 0.0
    return DiversityReading(role, n, diversity)


def fitness_stagnating(
    db_path: Path | str, role: str, *,
    lookback: int = _STAGNATION_LOOKBACK, eps: float = 0.01,
) -> bool:
    """True when the role's mean genome fitness has stopped improving.

    Compares the mean fitness of the oldest vs. newest of the last ``lookback``
    rated generations. Insufficient history → not stagnating (we don't boost
    mutation on a population we can't yet judge)."""
    with connect(Path(db_path)) as c:
        rows = c.execute(
            "SELECT generation, AVG(fitness) AS mean_fit FROM genomes "
            "WHERE role=? AND fitness IS NOT NULL "
            "GROUP BY generation ORDER BY generation DESC LIMIT ?",
            (role, int(max(2, lookback))),
        ).fetchall()
    pts = [(int(r["generation"]), float(r["mean_fit"]))
           for r in rows if r["mean_fit"] is not None]
    if len(pts) < 2:
        return False
    pts.sort(key=lambda gp: gp[0])      # oldest → newest
    return (pts[-1][1] - pts[0][1]) <= eps


def adaptive_mutation(
    diversity: float,
    *,
    base: float = 0.7,
    lo: float = 0.2,
    hi: float = 0.95,
    target: float = 0.5,
    gain: float = 0.6,
    stagnating: bool = False,
    stagnation_boost: float = 0.2,
) -> tuple[float, float]:
    """Map (diversity, stagnation) → (mutation_prob, mutation_strength).

    * ``prob`` rises as diversity falls below ``target`` (explore when converged)
      and falls when diversity exceeds it (exploit when varied), with an extra
      kick when fitness has plateaued. Clamped to ``[lo, hi]``.
    * ``strength`` (0..1) scales how *much* each mutation changes — more novelty
      absorbed and faster churn when the pool is converged/stagnant.
    """
    target = max(1e-6, float(target))
    gap = target - diversity                      # >0 when too converged
    prob = base + gain * gap + (stagnation_boost if stagnating else 0.0)
    prob = max(lo, min(hi, prob))
    strength = max(0.0, gap) / target + (0.34 if stagnating else 0.0)
    strength = max(0.0, min(1.0, strength))
    return (prob, strength)

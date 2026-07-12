"""Adapter from CompanyConfig fields to a focused OrganismConfig.

Keeping a small dataclass here lets the organism module be tested
without depending on the full pydantic CompanyConfig.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class OrganismConfig:
    enabled: bool = False
    mutation_prob: float = 0.7
    skill_top_k: int = 3
    playbook_top_k: int = 5
    min_eval_score: float = 0.7
    breed_on_hire: bool = True
    section_cap: int = 12
    # ---- adaptive mutation (anti-convergence) ----
    # When True, the breeder raises mutation when a role's gene pool converges
    # or its fitness plateaus, and lowers it when the pool is diverse and
    # improving. mutation_prob above is the *baseline* it adapts around.
    adaptive_mutation: bool = True
    mutation_prob_min: float = 0.2
    mutation_prob_max: float = 0.95
    diversity_target: float = 0.5
    diversity_gain: float = 0.6
    stagnation_boost: float = 0.2


def organism_config_from_company(cfg) -> OrganismConfig:
    """Build an OrganismConfig from a CompanyConfig (or any object exposing
    the same attribute names). Tolerant of partial objects."""
    g = lambda k, d: getattr(cfg, f"organism_{k}", d) if cfg is not None else d
    return OrganismConfig(
        enabled=bool(g("enabled", False)),
        mutation_prob=float(g("mutation_prob", 0.7)),
        skill_top_k=int(g("skill_top_k", 3)),
        playbook_top_k=int(g("playbook_top_k", 5)),
        min_eval_score=float(g("min_eval_score", 0.7)),
        breed_on_hire=bool(g("breed_on_hire", True)),
        section_cap=int(g("section_cap", 12)),
        adaptive_mutation=bool(g("adaptive_mutation", True)),
        mutation_prob_min=float(g("mutation_prob_min", 0.2)),
        mutation_prob_max=float(g("mutation_prob_max", 0.95)),
        diversity_target=float(g("diversity_target", 0.5)),
        diversity_gain=float(g("diversity_gain", 0.6)),
        stagnation_boost=float(g("stagnation_boost", 0.2)),
    )

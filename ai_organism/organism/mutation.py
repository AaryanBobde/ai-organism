"""Mutation + crossover operators on genome sections.

These are deterministic given the seed (RNG seeded by
``(role, period, vacancy_id_or_index)``) so:

* The same vacancy filled twice produces the same child genome.
* Tests can assert exact section contents.
* No LLM calls are made — the operators compose from existing skill
  cards and parent sections.

An optional LLM-augmented operator is sketched in ``llm_mutate`` but
disabled by default; the mainline uses only structural composition.
"""
from __future__ import annotations

import hashlib
import random
from typing import Any


def _seed_for(role: str, period: str, key: str | int) -> int:
    """Stable 64-bit seed derived from breeding context."""
    h = hashlib.sha256(f"{role}|{period}|{key}".encode("utf-8")).digest()
    return int.from_bytes(h[:8], "big", signed=False)


def _weighted_merge(
    rng: random.Random,
    a: list[str],
    b: list[str],
    *,
    weight_a: float,
    weight_b: float,
    cap: int,
) -> list[str]:
    """Sample items from `a` and `b` proportional to their weights.

    Both inputs are de-duplicated before sampling. Output preserves
    *first-seen* order of survivors and is capped at `cap` items.
    """
    a = list(dict.fromkeys(a or []))
    b = list(dict.fromkeys(b or []))
    if not a and not b:
        return []
    pool: list[tuple[str, float]] = []
    pool.extend((x, max(0.05, weight_a)) for x in a)
    pool.extend((x, max(0.05, weight_b)) for x in b)
    # Deduplicate by item; if same item came from both parents, sum weights.
    merged: dict[str, float] = {}
    for item, w in pool:
        merged[item] = merged.get(item, 0.0) + w
    items = list(merged.items())
    rng.shuffle(items)
    items.sort(key=lambda x: x[1], reverse=True)
    return [item for item, _ in items[:cap]]


def crossover(
    *,
    parent_a_sections: dict[str, Any],
    parent_b_sections: dict[str, Any],
    fitness_a: float,
    fitness_b: float,
    role: str,
    period: str,
    key: str | int,
    section_cap: int = 12,
) -> dict[str, Any]:
    """Produce a child sections dict from two parents.

    * List sections (principles/heuristics/antipatterns) are weighted-
      merged by parent fitness; ties broken by RNG. The merge is
      *order-stable* (highest-weight items first) and capped.
    * Scalars (focus, tone) take the higher-fitness parent's value;
      ties broken by RNG.
    """
    rng = random.Random(_seed_for(role, period, key))
    f_a = max(0.01, float(fitness_a))
    f_b = max(0.01, float(fitness_b))
    child: dict[str, Any] = {}
    for k in ("principles", "heuristics", "antipatterns"):
        child[k] = _weighted_merge(
            rng,
            list(parent_a_sections.get(k, []) or []),
            list(parent_b_sections.get(k, []) or []),
            weight_a=f_a, weight_b=f_b, cap=section_cap,
        )
    for k in ("focus", "tone"):
        a_val = (parent_a_sections.get(k) or "").strip() if isinstance(parent_a_sections.get(k), str) else ""
        b_val = (parent_b_sections.get(k) or "").strip() if isinstance(parent_b_sections.get(k), str) else ""
        if not a_val and not b_val:
            child[k] = ""
        elif not a_val:
            child[k] = b_val
        elif not b_val:
            child[k] = a_val
        elif f_a > f_b:
            child[k] = a_val
        elif f_b > f_a:
            child[k] = b_val
        else:
            child[k] = rng.choice([a_val, b_val])
    return child


def mutate(
    sections: dict[str, Any],
    *,
    role: str,
    period: str,
    key: str | int,
    skill_lessons: list[str],
    antipattern_lessons: list[str] | None = None,
    section_cap: int = 12,
    mutation_prob: float = 0.7,
    strength: float = 0.0,
) -> dict[str, Any]:
    """Apply small, structured mutations.

    Operators (each independently gated by `mutation_prob`):

    1. Add up to ``1 + round(2*strength)`` unseen `skill_lessons` to `heuristics`.
    2. Add up to one new `antipattern_lessons` entry.
    3. Remove the oldest heuristic when the section fills — sooner under high
       `strength`, churning the pool faster when it has converged.

    ``strength`` (0..1) is the *amount* of change per mutation and is set
    adaptively by the breeder from the role's genetic diversity (see
    ``organism.diversity.adaptive_mutation``): a converged/stagnant pool mutates
    harder to escape the local optimum.
    """
    rng = random.Random(_seed_for(role, period, key) ^ 0xA5A5)
    out = {k: (list(v) if isinstance(v, list) else v) for k, v in sections.items()}
    strength = max(0.0, min(1.0, float(strength)))

    def _maybe(p: float) -> bool:
        return rng.random() < p

    # 1) absorb new skill lessons — more of them when mutating hard.
    n_absorb = 1 + int(round(2 * strength))
    if skill_lessons and _maybe(mutation_prob):
        existing = set(out.get("heuristics", []) or [])
        new = [s for s in skill_lessons if s not in existing][:n_absorb]
        out["heuristics"] = list(out.get("heuristics", []) or []) + new

    # 2) absorb antipatterns.
    if antipattern_lessons and _maybe(mutation_prob):
        existing = set(out.get("antipatterns", []) or [])
        new = [s for s in antipattern_lessons if s not in existing][:1]
        out["antipatterns"] = list(out.get("antipatterns", []) or []) + new

    # 3) prune oldest heuristic if the section is getting full. The fill
    # threshold drops with strength (0.8·cap → ~0.5·cap), so a converged pool
    # sheds old doctrine faster — genetic drift that reopens the search.
    h = list(out.get("heuristics", []) or [])
    prune_threshold = int(section_cap * (0.8 - 0.3 * strength))
    if len(h) > prune_threshold and _maybe(mutation_prob):
        h = h[1:]
        out["heuristics"] = h

    # Final cap (defensive).
    for k in ("principles", "heuristics", "antipatterns"):
        if isinstance(out.get(k), list) and len(out[k]) > section_cap:
            out[k] = out[k][-section_cap:]
    return out

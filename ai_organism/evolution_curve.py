"""Evolution learning curve — does breeding actually make the org better?

This is the proof behind the metaphor. Each genome carries a ``generation`` and,
once it has been run and reviewed, a ``fitness`` (an EMA of the composite scores
earned by agents running it — see ``GenomeStore.record_outcome``, fed from
``ReviewPeriod.finalize``). Plotting mean fitness against generation answers the
only question that matters: **is selection pressure compounding?**

``evolution_curve(db_path)`` is a pure read. It prefers *recorded* genome fitness
(``basis="recorded"``). Before any review has folded outcomes back in, it falls
back to a *projected* basis: the latest composite KPI of each active agent,
grouped by the generation of the genome that agent effectively runs (its explicit
assignment, else the role's canonical genome). That way the curve is meaningful
immediately after a run and becomes ground-truth as reviews accrue.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .db import connect


def _trend(deltas: list[tuple[int, float]]) -> tuple[str, float, float | None]:
    """Given (generation, fitness) points, return (verdict, slope, delta).

    slope = least-squares fitness-per-generation; delta = last − first.
    """
    if len(deltas) < 2:
        return ("insufficient", 0.0, None)
    xs = [g for g, _ in deltas]
    ys = [f for _, f in deltas]
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    denom = sum((x - mx) ** 2 for x in xs)
    slope = 0.0 if denom == 0 else sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom
    delta = ys[-1] - ys[0]
    if delta > 0.02:
        verdict = "improving"
    elif delta < -0.02:
        verdict = "declining"
    else:
        verdict = "flat"
    return (verdict, slope, delta)


def _recorded_points(c) -> list[dict[str, Any]]:
    rows = c.execute(
        "SELECT generation, "
        "       COUNT(*) AS genomes, "
        "       COUNT(fitness) AS rated, "
        "       AVG(fitness) AS mean_fitness "
        "FROM genomes GROUP BY generation ORDER BY generation"
    ).fetchall()
    return [
        {
            "generation": int(r["generation"]),
            "genomes": int(r["genomes"]),
            "rated": int(r["rated"] or 0),
            "mean_fitness": (None if r["mean_fitness"] is None
                             else round(float(r["mean_fitness"]), 4)),
        }
        for r in rows
    ]


def _projected_points(c) -> list[dict[str, Any]]:
    """Mean latest composite of active agents, grouped by effective generation.

    Effective generation = the agent's explicitly assigned genome, else the
    highest-generation active genome for the agent's role (the canonical the
    runtime would resolve via ``GenomeStore.for_agent``).
    """
    rows = c.execute(
        """
        WITH latest AS (
            SELECT k.agent_id, k.value
            FROM kpis k
            WHERE k.metric='composite'
              AND k.period = (SELECT MAX(k2.period) FROM kpis k2
                              WHERE k2.agent_id=k.agent_id AND k2.metric='composite')
        ),
        eff AS (
            SELECT a.id AS agent_id,
                   COALESCE(
                       (SELECT g.generation FROM genome_assignments ga
                          JOIN genomes g ON g.id = ga.genome_id
                         WHERE ga.agent_id = a.id),
                       (SELECT MAX(g2.generation) FROM genomes g2
                         WHERE g2.role = a.role AND g2.status='active')
                   ) AS generation
            FROM agents a WHERE a.status='active'
        )
        SELECT eff.generation AS generation,
               COUNT(latest.value) AS rated,
               AVG(latest.value) AS mean_fitness
        FROM eff JOIN latest ON latest.agent_id = eff.agent_id
        WHERE eff.generation IS NOT NULL
        GROUP BY eff.generation ORDER BY eff.generation
        """
    ).fetchall()
    return [
        {
            "generation": int(r["generation"]),
            "genomes": 0,
            "rated": int(r["rated"] or 0),
            "mean_fitness": (None if r["mean_fitness"] is None
                             else round(float(r["mean_fitness"]), 4)),
        }
        for r in rows
    ]


def evolution_curve(db_path: Path | str) -> dict[str, Any]:
    db_path = Path(db_path)
    with connect(db_path) as c:
        points = _recorded_points(c)
        basis = "recorded"
        if not any(p["mean_fitness"] is not None for p in points):
            projected = _projected_points(c)
            if projected:
                points = projected
                basis = "projected"
            elif not points:
                basis = "empty"
            else:
                basis = "empty"  # genomes exist but nothing rated yet

    rated_points = [(p["generation"], p["mean_fitness"])
                    for p in points if p["mean_fitness"] is not None]
    verdict, slope, delta = _trend(rated_points)

    generations = [p["generation"] for p in points]
    best_gen = None
    if rated_points:
        best_gen = max(rated_points, key=lambda gp: gp[1])[0]
    mean_fitness = (round(sum(f for _, f in rated_points) / len(rated_points), 4)
                    if rated_points else None)

    return {
        "points": points,
        "basis": basis,
        "generations": len(generations),
        "latest_generation": max(generations) if generations else 0,
        "best_generation": best_gen,
        "trend": verdict,
        "slope": round(slope, 4),
        "delta": (None if delta is None else round(delta, 4)),
        "mean_fitness": mean_fitness,
    }

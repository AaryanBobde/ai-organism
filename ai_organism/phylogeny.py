"""Phylogeny — the genome family tree.

Every genome is bred from one or two parents (crossover) and then mutated; the
``genome_lineage`` table records those parent→child links. This module reads the
whole forest as a layered graph the UI draws as a phylogenetic tree: generation
runs top→down, ancestry connects the rows, and each node is tinted by its fitness.

Pure read. ``phylogeny(db_path)`` returns logical nodes + edges; the web layer
turns generations into rows and lays the nodes out.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .db import connect


def _health(fit: float | None) -> str:
    if fit is None:
        return "unknown"
    if fit >= 0.66:
        return "good"
    if fit >= 0.4:
        return "fair"
    return "poor"


def phylogeny(db_path: Path | str, *, limit: int = 400) -> dict[str, Any]:
    """Return the genome lineage forest.

    nodes: ``{id, role, generation, fitness, health, status, note, uses}``
    edges: ``{parent, child, kind}``  (kind ∈ crossover_a/crossover_b)
    Plus ``generations`` (sorted distinct) and per-generation counts.
    """
    db_path = Path(db_path)
    limit = max(1, min(2000, int(limit)))
    with connect(db_path) as c:
        grows = c.execute(
            "SELECT id, role, generation, fitness, status, note, uses "
            "FROM genomes ORDER BY generation, role, id LIMIT ?",
            (limit,),
        ).fetchall()
        node_ids = {int(r["id"]) for r in grows}
        lrows = c.execute(
            "SELECT child_id, parent_id, kind FROM genome_lineage ORDER BY ts, child_id"
        ).fetchall()

    nodes = [
        {
            "id": int(r["id"]),
            "role": r["role"],
            "generation": int(r["generation"]),
            "fitness": (None if r["fitness"] is None else round(float(r["fitness"]), 4)),
            "health": _health(None if r["fitness"] is None else float(r["fitness"])),
            "status": r["status"],
            "note": r["note"],
            "uses": int(r["uses"] or 0),
        }
        for r in grows
    ]
    edges = [
        {"parent": int(r["parent_id"]), "child": int(r["child_id"]),
         "kind": r["kind"]}
        for r in lrows
        if int(r["parent_id"]) in node_ids and int(r["child_id"]) in node_ids
    ]

    gens = sorted({n["generation"] for n in nodes})
    by_gen = {g: [n for n in nodes if n["generation"] == g] for g in gens}
    return {
        "nodes": nodes,
        "edges": edges,
        "generations": gens,
        "counts": {g: len(by_gen[g]) for g in gens},
        "total": len(nodes),
    }

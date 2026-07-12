"""Genome — versioned role DNA.

A genome is a small, structured representation of an operational system
prompt. Splitting it into named sections (instead of a free-form string)
makes the breeding operators (crossover, mutation) deterministic and
diff-friendly, and lets ``ai-organism genome show`` render readable lineage.

Lifecycle:
    `seed_genesis(role, ...)` -> active gen-0 genome
    `breed(parents, role, ...)` -> active gen-N child (lineage rows added)
    `assign(agent_id, genome_id)` -> agent uses this genome
    `retire(genome_id, fitness)` -> status='retired', fitness recorded

The on-disk system_prompt is *cached* alongside the structured sections:
read paths never re-render, write paths always do. Mutation/crossover
operate on the structured sections and re-render in one place.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..db import connect
from ..util import now_iso, transaction, write_audit


# ---------------------------------------------------------------------------
# Section model
# ---------------------------------------------------------------------------

# A genome's "DNA" is the union of these named text sections plus a
# `traits` dict. Lists are de-duplicated and order-preserving.
_DEFAULT_SECTIONS: dict[str, Any] = {
    "principles": [],     # high-level doctrine ("ship small, verify before you claim")
    "heuristics": [],     # actionable how-tos, often skill-card derived
    "antipatterns": [],   # things observed to backfire ("don't grade your own work")
    "focus": "",          # one-liner: what this role optimizes for in the current org
    "tone": "concise, evidence-first, technically rigorous",
}


def _normalize_sections(raw: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {k: (list(v) if isinstance(v, list) else v) for k, v in _DEFAULT_SECTIONS.items()}
    if not raw:
        return out
    for k, v in raw.items():
        if k in ("principles", "heuristics", "antipatterns"):
            if isinstance(v, list):
                seen: set[str] = set()
                cleaned: list[str] = []
                for item in v:
                    s = str(item).strip()
                    if s and s not in seen:
                        seen.add(s)
                        cleaned.append(s)
                out[k] = cleaned
        elif k in ("focus", "tone"):
            if isinstance(v, str):
                out[k] = v.strip()
    return out


def _bound_sections(sections: dict[str, Any], cap: int) -> dict[str, Any]:
    """Trim each list section to at most `cap` items (keep most recent)."""
    out = dict(sections)
    for k in ("principles", "heuristics", "antipatterns"):
        if isinstance(out.get(k), list) and len(out[k]) > cap:
            out[k] = out[k][-cap:]
    return out


def render_system_prompt(role: str, sections: dict[str, Any]) -> str:
    """Render the genome's structured sections into the operative prompt body."""
    s = _normalize_sections(sections)
    parts: list[str] = []
    parts.append(f"# Role doctrine ({role})")
    if s.get("focus"):
        parts.append(f"## Focus\n{s['focus']}")
    if s.get("principles"):
        parts.append("## Principles\n" + "\n".join(f"- {x}" for x in s["principles"]))
    if s.get("heuristics"):
        parts.append("## Heuristics (battle-tested)\n" + "\n".join(f"- {x}" for x in s["heuristics"]))
    if s.get("antipatterns"):
        parts.append("## Anti-patterns (do not do)\n" + "\n".join(f"- {x}" for x in s["antipatterns"]))
    if s.get("tone"):
        parts.append(f"## Tone\n{s['tone']}")
    return "\n\n".join(parts).strip() + "\n"


# ---------------------------------------------------------------------------
# Genome dataclass
# ---------------------------------------------------------------------------

@dataclass
class Genome:
    id: int
    role: str
    generation: int
    parent_a: int | None
    parent_b: int | None
    created_ts: str
    sections: dict[str, Any]
    system_prompt: str
    fitness: float | None
    uses: int
    status: str
    retired_ts: str | None
    note: str | None = None

    @classmethod
    def from_row(cls, row) -> "Genome":
        return cls(
            id=int(row["id"]),
            role=row["role"],
            generation=int(row["generation"]),
            parent_a=row["parent_a"],
            parent_b=row["parent_b"],
            created_ts=row["created_ts"],
            sections=json.loads(row["sections_json"]),
            system_prompt=row["system_prompt"],
            fitness=(None if row["fitness"] is None else float(row["fitness"])),
            uses=int(row["uses"] or 0),
            status=row["status"],
            retired_ts=row["retired_ts"],
            note=row["note"] if "note" in row.keys() else None,
        )


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

class GenomeStore:
    """SQLite-backed CRUD + lineage for genomes.

    Every public mutator is transactional and writes an audit row with
    actor_id=None (organism is a system actor).
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    # ---- create ----

    def create(
        self,
        *,
        role: str,
        sections: dict[str, Any],
        generation: int = 0,
        parent_a: int | None = None,
        parent_b: int | None = None,
        section_cap: int = 12,
        note: str | None = None,
    ) -> Genome:
        normalized = _bound_sections(_normalize_sections(sections), cap=section_cap)
        prompt = render_system_prompt(role, normalized)
        ts = now_iso()
        with connect(self.db_path) as c:
            with transaction(c):
                cur = c.execute(
                    "INSERT INTO genomes (role, generation, parent_a, parent_b, "
                    "created_ts, sections_json, system_prompt, status, note) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)",
                    (role, int(generation), parent_a, parent_b, ts,
                     json.dumps(normalized, sort_keys=True),
                     prompt, note),
                )
                gid = int(cur.lastrowid or 0)
                for pid, kind in (
                    (parent_a, "crossover_a"),
                    (parent_b, "crossover_b"),
                ):
                    if pid is not None:
                        c.execute(
                            "INSERT OR IGNORE INTO genome_lineage "
                            "(child_id, parent_id, kind, ts) VALUES (?, ?, ?, ?)",
                            (gid, pid, kind, ts),
                        )
                write_audit(
                    c, event="genome.create", actor_id=None,
                    payload={"genome_id": gid, "role": role,
                             "generation": generation,
                             "parents": [parent_a, parent_b]},
                )
        rec = self.get(gid)
        assert rec is not None
        return rec

    def seed_genesis(self, role: str, *, focus: str = "", section_cap: int = 12) -> Genome:
        """Create a generation-0 canonical genome for a role if none exists.

        Idempotent — returns the existing canonical when present.
        """
        existing = self.canonical(role)
        if existing is not None:
            return existing
        sections = {
            "principles": [
                "Ship small, verifiable increments.",
                "Always cite evidence before claiming a task is done.",
                "Prefer tools over prose; one concrete action per turn.",
            ],
            "heuristics": [],
            "antipatterns": [
                "Do not grade your own work.",
                "Do not invent APIs or facts; verify or escalate.",
            ],
            "focus": focus or f"Excel as a {role}; raise the team's outcomes KPI.",
            "tone": "concise, evidence-first, technically rigorous",
        }
        return self.create(role=role, sections=sections, generation=0,
                           section_cap=section_cap, note="genesis")

    # ---- read ----

    def get(self, genome_id: int) -> Genome | None:
        with connect(self.db_path) as c:
            row = c.execute(
                "SELECT * FROM genomes WHERE id=?", (int(genome_id),)
            ).fetchone()
        return Genome.from_row(row) if row else None

    def canonical(self, role: str) -> Genome | None:
        """The current best representative genome for a role: highest
        generation among `status='active'`."""
        with connect(self.db_path) as c:
            row = c.execute(
                "SELECT * FROM genomes WHERE role=? AND status='active' "
                "ORDER BY generation DESC, id DESC LIMIT 1",
                (role,),
            ).fetchone()
        return Genome.from_row(row) if row else None

    def by_role(self, role: str, *, status: str | None = None) -> list[Genome]:
        sql = "SELECT * FROM genomes WHERE role=?"
        params: list = [role]
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY generation DESC, id DESC"
        with connect(self.db_path) as c:
            rows = c.execute(sql, tuple(params)).fetchall()
        return [Genome.from_row(r) for r in rows]

    def lineage(self, genome_id: int) -> list[tuple[int, int, str]]:
        with connect(self.db_path) as c:
            rows = c.execute(
                "SELECT child_id, parent_id, kind FROM genome_lineage "
                "WHERE child_id=? OR parent_id=? ORDER BY ts",
                (int(genome_id), int(genome_id)),
            ).fetchall()
        return [(int(r["child_id"]), int(r["parent_id"]), r["kind"]) for r in rows]

    # ---- assignments ----

    def assign(self, agent_id: str, genome_id: int) -> None:
        with connect(self.db_path) as c:
            with transaction(c):
                c.execute(
                    "INSERT INTO genome_assignments (agent_id, genome_id, assigned_ts) "
                    "VALUES (?, ?, ?) "
                    "ON CONFLICT(agent_id) DO UPDATE SET "
                    "genome_id=excluded.genome_id, assigned_ts=excluded.assigned_ts",
                    (agent_id, int(genome_id), now_iso()),
                )
                c.execute(
                    "UPDATE genomes SET uses = uses + 1 WHERE id=?",
                    (int(genome_id),),
                )
                write_audit(
                    c, event="genome.assign", actor_id=None,
                    payload={"agent_id": agent_id, "genome_id": int(genome_id)},
                )

    def for_agent(self, agent_id: str) -> Genome | None:
        with connect(self.db_path) as c:
            row = c.execute(
                "SELECT g.* FROM genomes g "
                "JOIN genome_assignments a ON a.genome_id = g.id "
                "WHERE a.agent_id=?",
                (agent_id,),
            ).fetchone()
        if row is not None:
            return Genome.from_row(row)
        # Fallback: canonical for the agent's role.
        with connect(self.db_path) as c:
            arow = c.execute(
                "SELECT role FROM agents WHERE id=?", (agent_id,)
            ).fetchone()
        if arow is None:
            return None
        return self.canonical(arow["role"])

    # ---- retire ----

    def retire(self, genome_id: int, *, fitness: float | None) -> None:
        with connect(self.db_path) as c:
            with transaction(c):
                c.execute(
                    "UPDATE genomes SET status='retired', retired_ts=?, "
                    "fitness=COALESCE(?, fitness) WHERE id=? AND status='active'",
                    (now_iso(), fitness, int(genome_id)),
                )
                write_audit(
                    c, event="genome.retire", actor_id=None,
                    payload={"genome_id": int(genome_id), "fitness": fitness},
                )

    def record_outcome(self, genome_id: int, score: float, *,
                       alpha: float = 0.4) -> float:
        """Fold a realised outcome (an agent's composite, 0..1) into a genome's
        fitness as an exponential moving average — recency-weighted so a genome's
        fitness tracks how agents running it are *currently* performing.

        Seeds with the first score when no fitness exists yet. Returns the new
        fitness. This is the bridge from review outcomes to genome selection
        pressure and the evolution learning curve.
        """
        alpha = max(0.0, min(1.0, float(alpha)))
        with connect(self.db_path) as c:
            with transaction(c):
                row = c.execute(
                    "SELECT fitness FROM genomes WHERE id=?", (int(genome_id),)
                ).fetchone()
                if row is None:
                    return float(score)
                prev = row["fitness"]
                new = (float(score) if prev is None
                       else (1 - alpha) * float(prev) + alpha * float(score))
                c.execute(
                    "UPDATE genomes SET fitness=? WHERE id=?",
                    (new, int(genome_id)),
                )
                write_audit(
                    c, event="genome.fitness", actor_id=None,
                    payload={"genome_id": int(genome_id), "score": round(float(score), 4),
                             "fitness": round(new, 4)},
                )
        return new

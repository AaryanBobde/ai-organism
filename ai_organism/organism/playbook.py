"""Playbook — per-role markdown summary regenerated each period.

The playbook is the "company knowledge" for a role: a digest of the
top skill cards plus the period's verified wins. Every agent in the
role sees the *current* playbook in their system prompt (when
``organism_enabled``).

Generation is template-only (no LLM): the inputs are already curated
(skill cards mined from verified outcomes), so we just need to render
them in a readable shape.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..db import connect
from ..util import now_iso, transaction, write_audit
from .skills import SkillStore


@dataclass
class Playbook:
    role: str
    version: int
    body_md: str
    period: str | None
    updated_ts: str

    @classmethod
    def from_row(cls, row) -> "Playbook":
        return cls(
            role=row["role"],
            version=int(row["version"]),
            body_md=row["body_md"],
            period=row["period"],
            updated_ts=row["updated_ts"],
        )


class PlaybookStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def get(self, role: str) -> Playbook | None:
        with connect(self.db_path) as c:
            row = c.execute(
                "SELECT * FROM playbooks WHERE role=?", (role,),
            ).fetchone()
        return Playbook.from_row(row) if row else None

    def history(self, role: str, *, limit: int = 20) -> list[Playbook]:
        with connect(self.db_path) as c:
            rows = c.execute(
                "SELECT role, version, body_md, period, generated_ts AS updated_ts "
                "FROM playbook_history WHERE role=? "
                "ORDER BY version DESC LIMIT ?",
                (role, int(limit)),
            ).fetchall()
        return [Playbook.from_row(r) for r in rows]

    def write(
        self, *, role: str, body_md: str, period: str | None,
    ) -> Playbook:
        ts = now_iso()
        with connect(self.db_path) as c:
            with transaction(c):
                row = c.execute(
                    "SELECT version FROM playbooks WHERE role=?", (role,),
                ).fetchone()
                version = (int(row["version"]) + 1) if row else 1
                if row is None:
                    c.execute(
                        "INSERT INTO playbooks (role, version, body_md, period, updated_ts) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (role, version, body_md, period, ts),
                    )
                else:
                    c.execute(
                        "UPDATE playbooks SET version=?, body_md=?, period=?, updated_ts=? "
                        "WHERE role=?",
                        (version, body_md, period, ts, role),
                    )
                c.execute(
                    "INSERT INTO playbook_history (role, version, body_md, period, generated_ts) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (role, version, body_md, period, ts),
                )
                write_audit(c, event="playbook.update", actor_id=None,
                            payload={"role": role, "version": version,
                                     "period": period,
                                     "len": len(body_md)})
        return Playbook(role=role, version=version, body_md=body_md,
                        period=period, updated_ts=ts)


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------

def generate_playbook(
    db_path: Path,
    *,
    role: str,
    period: str | None = None,
    top_k: int = 5,
) -> str:
    """Render a markdown playbook for `role` from the current skill library."""
    store = SkillStore(db_path)
    cards = store.recommend_for_role(role, top_k=top_k)
    lines: list[str] = [f"# Playbook — {role}"]
    if period:
        lines.append(f"_Generated for period {period}._")
    if not cards:
        lines.append("\n_No verified skill cards yet. Earn high eval_scores to populate._")
        return "\n".join(lines) + "\n"
    lines.append("\n## Top skills (verified)")
    for c in cards:
        lines.append(f"\n### {c.name}  _(fitness {c.fitness:.2f}, uses {c.uses})_")
        if c.precondition:
            lines.append(f"- **When**: {c.precondition}")
        if c.steps:
            steps_compact = " / ".join(
                s.strip() for s in c.steps.splitlines() if s.strip()
            )[:400]
            lines.append(f"- **How**: {steps_compact}")
        if c.evidence_uri:
            lines.append(f"- **Evidence**: {c.evidence_uri}")
    # Cautionary section: low-eval recent tasks for the role.
    with connect(db_path) as c:
        rows = c.execute(
            "SELECT title FROM tasks "
            "WHERE owner_id IN (SELECT id FROM agents WHERE role=?) "
            "AND status='done' AND eval_score IS NOT NULL AND eval_score < 0.3 "
            "ORDER BY updated_ts DESC LIMIT 3",
            (role,),
        ).fetchall()
    if rows:
        lines.append("\n## Cautionary recent low-eval closures")
        for r in rows:
            lines.append(f"- {r['title']}")
    return "\n".join(lines) + "\n"

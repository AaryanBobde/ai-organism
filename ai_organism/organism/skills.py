"""Skill cards — distilled, evidence-backed micro-playbooks.

A SkillCard is mined post-hoc from a *verified* task closure (status=done,
sibling-evaluated with score >= ``min_eval_score``). It captures:

* preconditions (when this applies)
* steps (what worked)
* evidence (link/uri to the artifact that proved it worked)
* fitness (cumulative weighted score from successful uses)

Mining is idempotent per ``(period, source_task_id)`` via
``organism_events(kind='mine_skill')``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..db import connect
from ..util import now_iso, transaction, write_audit


def _slug(name: str, max_len: int = 60) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return (s or "skill")[:max_len]


@dataclass
class SkillCard:
    id: int
    role: str
    name: str
    precondition: str
    steps: str
    evidence_uri: str | None
    source_task_id: str | None
    source_agent_id: str | None
    fitness: float
    uses: int
    successes: int
    created_ts: str
    retired_ts: str | None
    status: str

    @classmethod
    def from_row(cls, row) -> "SkillCard":
        return cls(
            id=int(row["id"]),
            role=row["role"],
            name=row["name"],
            precondition=row["precondition"],
            steps=row["steps"],
            evidence_uri=row["evidence_uri"],
            source_task_id=row["source_task_id"],
            source_agent_id=row["source_agent_id"],
            fitness=float(row["fitness"] or 0.0),
            uses=int(row["uses"] or 0),
            successes=int(row["successes"] or 0),
            created_ts=row["created_ts"],
            retired_ts=row["retired_ts"],
            status=row["status"],
        )

    def to_lesson(self) -> str:
        """Single-line summary suitable for splicing into a genome heuristic."""
        cond = (self.precondition or "").strip().rstrip(".")
        steps = (self.steps or "").strip().splitlines()
        first_step = steps[0].strip() if steps else ""
        if cond and first_step:
            return f"When {cond.lower()}: {first_step}"
        return cond or first_step or self.name


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

class SkillStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    # ---- CRUD ----

    def upsert(
        self,
        *,
        role: str,
        name: str,
        precondition: str,
        steps: str,
        evidence_uri: str | None = None,
        source_task_id: str | None = None,
        source_agent_id: str | None = None,
        fitness: float = 0.5,
    ) -> SkillCard:
        ts = now_iso()
        with connect(self.db_path) as c:
            with transaction(c):
                row = c.execute(
                    "SELECT id, fitness, evidence_uri FROM skill_cards WHERE role=? AND name=?",
                    (role, name),
                ).fetchone()
                if row is None:
                    cur = c.execute(
                        "INSERT INTO skill_cards "
                        "(role, name, precondition, steps, evidence_uri, "
                        "source_task_id, source_agent_id, fitness, created_ts) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (role, name, precondition, steps, evidence_uri,
                         source_task_id, source_agent_id, float(fitness), ts),
                    )
                    sid = int(cur.lastrowid or 0)
                    write_audit(c, event="skill.create", actor_id=None,
                                payload={"skill_id": sid, "role": role,
                                         "name": name, "fitness": fitness,
                                         "source_task_id": source_task_id})
                else:
                    sid = int(row["id"])
                    new_fit = max(float(row["fitness"] or 0.0), float(fitness))
                    new_ev = evidence_uri or row["evidence_uri"]
                    c.execute(
                        "UPDATE skill_cards SET precondition=?, steps=?, "
                        "evidence_uri=?, fitness=?, source_task_id=COALESCE(source_task_id,?), "
                        "source_agent_id=COALESCE(source_agent_id,?) WHERE id=?",
                        (precondition, steps, new_ev, new_fit,
                         source_task_id, source_agent_id, sid),
                    )
                    write_audit(c, event="skill.update", actor_id=None,
                                payload={"skill_id": sid, "fitness": new_fit})
        rec = self.get(sid)
        assert rec is not None
        return rec

    def get(self, skill_id: int) -> SkillCard | None:
        with connect(self.db_path) as c:
            row = c.execute(
                "SELECT * FROM skill_cards WHERE id=?", (int(skill_id),)
            ).fetchone()
        return SkillCard.from_row(row) if row else None

    def list(
        self, *, role: str | None = None, status: str = "active",
        limit: int = 50,
    ) -> list[SkillCard]:
        sql = "SELECT * FROM skill_cards WHERE 1=1"
        params: list = []
        if role:
            sql += " AND role=?"
            params.append(role)
        if status:
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY fitness DESC, id DESC LIMIT ?"
        params.append(int(limit))
        with connect(self.db_path) as c:
            rows = c.execute(sql, tuple(params)).fetchall()
        return [SkillCard.from_row(r) for r in rows]

    def search(self, query: str, *, role: str | None = None,
               limit: int = 5) -> list[SkillCard]:
        """Substring (LIKE) search across name + precondition + steps."""
        q = f"%{query.strip()}%"
        sql = ("SELECT * FROM skill_cards WHERE status='active' AND "
               "(name LIKE ? OR precondition LIKE ? OR steps LIKE ?)")
        params: list = [q, q, q]
        if role:
            sql += " AND role=?"
            params.append(role)
        sql += " ORDER BY fitness DESC, uses DESC LIMIT ?"
        params.append(int(limit))
        with connect(self.db_path) as c:
            rows = c.execute(sql, tuple(params)).fetchall()
        return [SkillCard.from_row(r) for r in rows]

    def recommend_for_role(self, role: str, *, top_k: int = 3) -> list[SkillCard]:
        """Top-K active cards for the role, sorted by fitness then recency."""
        return self.list(role=role, status="active", limit=top_k)

    # ---- usage telemetry ----

    def record_use(
        self, *, skill_id: int, agent_id: str,
        task_id: str | None = None, success: bool | None = None,
    ) -> int:
        with connect(self.db_path) as c:
            with transaction(c):
                cur = c.execute(
                    "INSERT INTO skill_uses (skill_id, agent_id, task_id, ts, success) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (int(skill_id), agent_id, task_id, now_iso(),
                     None if success is None else (1 if success else 0)),
                )
                use_id = int(cur.lastrowid or 0)
                c.execute(
                    "UPDATE skill_cards SET uses = uses + 1, "
                    "successes = successes + CASE WHEN ?=1 THEN 1 ELSE 0 END "
                    "WHERE id=?",
                    (1 if success else 0, int(skill_id)),
                )
                # Fitness drifts toward observed success rate.
                if success is not None:
                    row = c.execute(
                        "SELECT uses, successes, fitness FROM skill_cards WHERE id=?",
                        (int(skill_id),),
                    ).fetchone()
                    n = max(1, int(row["uses"] or 0))
                    sr = float(row["successes"] or 0) / n
                    # Bayesian-ish blend: keep some weight on initial mining fitness.
                    blended = 0.6 * float(row["fitness"] or 0.0) + 0.4 * sr
                    c.execute(
                        "UPDATE skill_cards SET fitness=? WHERE id=?",
                        (blended, int(skill_id)),
                    )
        return use_id

    def retire(self, skill_id: int, *, reason: str = "") -> None:
        with connect(self.db_path) as c:
            with transaction(c):
                c.execute(
                    "UPDATE skill_cards SET status='retired', retired_ts=? WHERE id=?",
                    (now_iso(), int(skill_id)),
                )
                write_audit(c, event="skill.retire", actor_id=None,
                            payload={"skill_id": int(skill_id), "reason": reason})


# ---------------------------------------------------------------------------
# Mining
# ---------------------------------------------------------------------------

def _period_window(db_path: Path, period: str) -> tuple[str | None, str | None]:
    """Return (start_ts, end_ts) of the period from the `turns` table.

    Returns (None, None) if we can't infer it (very early bootstrap), in
    which case mining will scan the whole task history.
    """
    if not (period.startswith("P") and period[1:].isdigit()):
        return (None, None)
    n = int(period[1:])
    with connect(db_path) as c:
        # Period N covers turns [(N-1)*K+1 .. N*K] using ts ordering.
        row = c.execute(
            "SELECT COUNT(*) AS total FROM turns"
        ).fetchone()
        total = int(row["total"]) if row else 0
        if total == 0:
            return (None, None)
        # Partition the turn history into N equal spans and mine the most recent;
        # duplicates are removed by (period, source_task_id) downstream.
        span = max(1, total // max(1, n))
        first_idx = max(0, (n - 1) * span)
        last_idx = min(total - 1, n * span - 1)
        rows = c.execute(
            "SELECT ts FROM turns ORDER BY id ASC LIMIT ? OFFSET ?",
            (last_idx - first_idx + 1, first_idx),
        ).fetchall()
        if not rows:
            return (None, None)
        return (rows[0]["ts"], rows[-1]["ts"])


def mine_period(
    db_path: Path,
    *,
    period: str,
    min_eval_score: float = 0.7,
) -> list[SkillCard]:
    """Mine SkillCards from tasks closed in `period` with verified high
    eval_scores. Idempotent via ``organism_events(kind='mine_skill',
    target_id=str(task_id), period=period)``.

    Returns the cards that were *newly created or updated*.
    """
    store = SkillStore(db_path)
    start_ts, end_ts = _period_window(db_path, period)

    clauses = ["status = 'done'", "eval_score IS NOT NULL", "eval_score >= ?"]
    params: list = [float(min_eval_score)]
    # Sibling-eval guard: evaluator must differ from owner (already enforced
    # at task.evaluate time, but defensive here).
    clauses.append("evaluator_id IS NOT NULL")
    clauses.append("evaluator_id <> COALESCE(owner_id, '')")
    if start_ts is not None:
        clauses.append("updated_ts >= ?")
        params.append(start_ts)
    if end_ts is not None:
        clauses.append("updated_ts <= ?")
        params.append(end_ts)
    sql = (f"SELECT id, owner_id, title, description, evidence_uri, eval_score "
           f"FROM tasks WHERE {' AND '.join(clauses)} ORDER BY updated_ts ASC")

    with connect(db_path) as c:
        rows = c.execute(sql, tuple(params)).fetchall()

    out: list[SkillCard] = []
    for r in rows:
        task_id = r["id"]
        owner_id = r["owner_id"]
        # Idempotence: skip already-mined.
        with connect(db_path) as c:
            already = c.execute(
                "SELECT 1 FROM organism_events "
                "WHERE period=? AND kind='mine_skill' AND target_id=?",
                (period, str(task_id)),
            ).fetchone()
            if already is not None:
                continue
            arow = c.execute(
                "SELECT role FROM agents WHERE id=?", (owner_id,)
            ).fetchone()
        if arow is None:
            continue
        role = arow["role"]
        title = r["title"] or ""
        desc = (r["description"] or "").strip()
        # Title becomes the skill name; first sentence of desc becomes
        # the precondition; remainder becomes the steps body.
        name = _slug(title) or f"task-{task_id}"
        precond, _, rest = desc.partition(".")
        precond = precond.strip() or title.strip()
        steps = rest.strip() or desc or title
        evidence = r["evidence_uri"]
        score = float(r["eval_score"] or 0.0)
        card = store.upsert(
            role=role, name=name,
            precondition=precond, steps=steps,
            evidence_uri=evidence,
            source_task_id=str(task_id),
            source_agent_id=owner_id,
            fitness=score,
        )
        with connect(db_path) as c:
            with transaction(c):
                c.execute(
                    "INSERT OR IGNORE INTO organism_events "
                    "(period, kind, target_id, ts, detail) "
                    "VALUES (?, 'mine_skill', ?, ?, ?)",
                    (period, str(task_id), now_iso(),
                     f"role={role} name={name} fitness={score:.3f}"),
                )
        out.append(card)
    return out


# Convenience: top "lessons" for a role, suitable for mutation input.
def top_lessons(db_path: Path, role: str, *, limit: int = 5) -> list[str]:
    cards = SkillStore(db_path).recommend_for_role(role, top_k=limit)
    return [c.to_lesson() for c in cards if c.to_lesson()]

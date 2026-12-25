"""Task system: parent/child trees with status rollup.

A task is open|in_progress|done|abandoned. Closing the last open child of a parent
auto-closes the parent ('done' if any child was 'done', else 'abandoned'). Rollup
recurses up the chain.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..db import connect


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _new_id() -> str:
    return "tk-" + uuid.uuid4().hex[:10]


OPEN_STATES = ("open", "in_progress")
TERMINAL_STATES = ("done", "abandoned")
_SENT_BACK = "[sent back] by"


@dataclass
class TaskRecord:
    id: str
    parent_id: str | None
    owner_id: str | None
    creator_id: str | None
    title: str
    description: str | None
    status: str
    priority: int
    deadline_ts: str | None
    created_ts: str
    updated_ts: str
    # Verifiable-outcomes fields.
    evidence_uri: str | None = None
    evaluator_id: str | None = None
    allow_no_evidence: int = 0
    eval_score: float | None = None
    # Auto-verification: creator-authored check command run at close.
    verify_cmd: str | None = None
    # Energy the owner earns when this closes 'done' (0 = no bounty).
    bounty: int = 0


_TASK_FIELDS = {
    "id", "parent_id", "owner_id", "creator_id", "title", "description",
    "status", "priority", "deadline_ts", "created_ts", "updated_ts",
    "evidence_uri", "evaluator_id", "allow_no_evidence", "eval_score",
    "verify_cmd", "bounty",
}


def _task_from_row(row: Any) -> TaskRecord:
    d = {k: v for k, v in dict(row).items() if k in _TASK_FIELDS}
    return TaskRecord(**d)


class TaskRegistry:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    # --- writes ---

    def create(
        self,
        *,
        title: str,
        creator_id: str | None,
        description: str | None = None,
        parent_id: str | None = None,
        owner_id: str | None = None,
        priority: int = 5,
        deadline_ts: str | None = None,
        allow_no_evidence: bool = False,
        verify_cmd: str | None = None,
        bounty: int = 0,
    ) -> TaskRecord:
        tid = _new_id()
        ts = _now()
        with connect(self.db_path) as c:
            if parent_id is not None and not c.execute(
                "SELECT 1 FROM tasks WHERE id=?", (parent_id,)
            ).fetchone():
                raise ValueError(f"parent task {parent_id!r} not found")
            c.execute(
                "INSERT INTO tasks (id, parent_id, owner_id, creator_id, title, description, "
                "status, priority, deadline_ts, created_ts, updated_ts, allow_no_evidence, "
                "verify_cmd, bounty) "
                "VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?)",
                (tid, parent_id, owner_id, creator_id, title, description,
                 priority, deadline_ts, ts, ts, 1 if allow_no_evidence else 0,
                 verify_cmd, max(0, int(bounty))),
            )
            # If parent was 'open' and we just added a child, bump parent to 'in_progress'.
            if parent_id is not None:
                c.execute(
                    "UPDATE tasks SET status='in_progress', updated_ts=? "
                    "WHERE id=? AND status='open'",
                    (ts, parent_id),
                )
        rec = self.get(tid)
        assert rec is not None
        return rec

    def assign(self, task_id: str, owner_id: str) -> None:
        with connect(self.db_path) as c:
            row = c.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise ValueError(f"no task {task_id}")
            if row["status"] in TERMINAL_STATES:
                raise ValueError(f"task {task_id} is {row['status']}; cannot reassign")
            c.execute(
                "UPDATE tasks SET owner_id=?, status=CASE WHEN status='open' THEN 'in_progress' ELSE status END, "
                "updated_ts=? WHERE id=?",
                (owner_id, _now(), task_id),
            )

    def close(self, task_id: str, *, status: str = "done",
              rollup: bool = True) -> list[str]:
        """Close a task and (with ``rollup``) finished parents. Returns the list of task ids that ended up closed (incl. parents)."""
        if status not in TERMINAL_STATES:
            raise ValueError(f"close status must be one of {TERMINAL_STATES}")
        closed: list[str] = []
        with connect(self.db_path) as c:
            row = c.execute("SELECT id, parent_id, status FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise ValueError(f"no task {task_id}")
            if row["status"] in TERMINAL_STATES:
                return []
            ts = _now()
            c.execute("UPDATE tasks SET status=?, updated_ts=? WHERE id=?", (status, ts, task_id))
            closed.append(task_id)

            # Walk up: any parent whose children are all terminal closes too.
            parent = row["parent_id"] if rollup else None
            while parent is not None:
                kids = c.execute(
                    "SELECT status FROM tasks WHERE parent_id=?", (parent,)
                ).fetchall()
                if not kids:
                    break
                statuses = {k["status"] for k in kids}
                if statuses & set(OPEN_STATES):
                    break  # at least one child still open
                # All children terminal: parent closes 'done' if ANY child was done, else 'abandoned'
                rolled = "done" if "done" in statuses else "abandoned"
                prow = c.execute(
                    "SELECT parent_id, status FROM tasks WHERE id=?", (parent,)
                ).fetchone()
                if prow is None or prow["status"] in TERMINAL_STATES:
                    break
                c.execute(
                    "UPDATE tasks SET status=?, updated_ts=? WHERE id=?",
                    (rolled, ts, parent),
                )
                closed.append(parent)
                parent = prow["parent_id"]
        return closed

    def reopen(self, task_id: str, *, reason: str, by: str, limit: int = 3) -> int:
        """Put a closed task (and any parent it closed) back in progress.

        The reason is added to the description, so the owner sees it next to the
        request. Returns how many times the task has now been sent back.
        """
        with connect(self.db_path) as c:
            row = c.execute(
                "SELECT parent_id, status, description FROM tasks WHERE id=?",
                (task_id,)).fetchone()
            if row is None:
                raise ValueError(f"no task {task_id}")
            if row["status"] not in TERMINAL_STATES:
                raise ValueError(f"task {task_id} is not closed")
            desc = row["description"] or ""
            n = desc.count(_SENT_BACK) + 1
            if n > limit:
                raise ValueError(
                    f"{task_id} was already sent back {limit} times. Give the work to "
                    "someone else, change the request, or tell the Founder")
            ts = _now()
            c.execute(
                "UPDATE tasks SET status='in_progress', description=?, eval_score=NULL, "
                "evaluator_id=NULL, evidence_uri=NULL, updated_ts=? WHERE id=?",
                (f"{desc}\n\n{_SENT_BACK} {by}: {reason}".strip(), ts, task_id))
            parent = row["parent_id"]
            while parent is not None:
                prow = c.execute("SELECT parent_id, status FROM tasks WHERE id=?",
                                 (parent,)).fetchone()
                if prow is None or prow["status"] not in TERMINAL_STATES:
                    break
                c.execute("UPDATE tasks SET status='in_progress', updated_ts=? WHERE id=?",
                          (ts, parent))
                parent = prow["parent_id"]
        return n

    def set_bounty(self, task_id: str, bounty: int) -> None:
        """Record the (escrowed) energy this task pays its owner on 'done'."""
        with connect(self.db_path) as c:
            c.execute(
                "UPDATE tasks SET bounty=?, updated_ts=? WHERE id=?",
                (max(0, int(bounty)), _now(), task_id),
            )

    def set_evidence(self, task_id: str, *, evidence_uri: str) -> None:
        """Record a verifiable evidence pointer for a task."""
        with connect(self.db_path) as c:
            c.execute(
                "UPDATE tasks SET evidence_uri=?, updated_ts=? WHERE id=?",
                (evidence_uri, _now(), task_id),
            )

    def evaluate(
        self,
        task_id: str,
        *,
        evaluator_id: str,
        score: float,
    ) -> None:
        """Sibling-evaluation for outcome verification.

        Stores `eval_score` and `evaluator_id` on the task. The KPI
        collector weights each done task by its eval_score; a self-closed
        task with no peer evaluator earns only half credit (unless the
        Founder created it with allow_no_evidence).
        """
        if not 0.0 <= float(score) <= 1.0:
            raise ValueError("evaluate score must be in [0.0, 1.0]")
        with connect(self.db_path) as c:
            row = c.execute(
                "SELECT creator_id, owner_id, status FROM tasks WHERE id=?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"no task {task_id}")
            if evaluator_id in (row["creator_id"], row["owner_id"]):
                raise ValueError(
                    "evaluator must not be the task creator or owner "
                    "(sibling-evaluation only)"
                )
            c.execute(
                "UPDATE tasks SET eval_score=?, evaluator_id=?, updated_ts=? "
                "WHERE id=?",
                (float(score), evaluator_id, _now(), task_id),
            )

    def record_auto_eval(self, task_id: str, *, score: float) -> None:
        """Machine verification score (evaluator 'verifier:auto').

        Bypasses the creator/owner restriction of `evaluate` — the verifier
        is not an agent, and the sibling rule is enforced upstream by only
        crediting checks whose author differs from the task owner.
        """
        from .verify import AUTO_EVALUATOR
        if not 0.0 <= float(score) <= 1.0:
            raise ValueError("auto-eval score must be in [0.0, 1.0]")
        with connect(self.db_path) as c:
            if not c.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
                raise ValueError(f"no task {task_id}")
            c.execute(
                "UPDATE tasks SET eval_score=?, evaluator_id=?, updated_ts=? "
                "WHERE id=?",
                (float(score), AUTO_EVALUATOR, _now(), task_id),
            )

    # --- reads ---

    def get(self, task_id: str) -> TaskRecord | None:
        with connect(self.db_path) as c:
            row = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            return _task_from_row(row) if row else None

    def list(
        self,
        *,
        owner_id: str | None = None,
        parent_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[TaskRecord]:
        clauses: list[str] = []
        params: list = []
        if owner_id is not None:
            clauses.append("owner_id=?")
            params.append(owner_id)
        if parent_id is not None:
            clauses.append("parent_id=?")
            params.append(parent_id)
        if status is not None:
            clauses.append("status=?")
            params.append(status)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM tasks {where} ORDER BY created_ts DESC LIMIT ?"
        params.append(limit)
        with connect(self.db_path) as c:
            rows = c.execute(sql, tuple(params)).fetchall()
        return [_task_from_row(r) for r in rows]

    def tree(self, root_id: str) -> str:
        """Render an indented ASCII tree for human inspection."""
        rec = self.get(root_id)
        if rec is None:
            return f"(no such task {root_id})"
        lines: list[str] = []

        def render(t: TaskRecord, depth: int) -> None:
            pad = "  " * depth
            lines.append(f"{pad}- [{t.status}] {t.id}: {t.title} (owner={t.owner_id or '-'})")
            with connect(self.db_path) as c:
                kids = c.execute(
                    "SELECT * FROM tasks WHERE parent_id=? ORDER BY created_ts", (t.id,)
                ).fetchall()
            for k in kids:
                render(_task_from_row(k), depth + 1)

        render(rec, 0)
        return "\n".join(lines)

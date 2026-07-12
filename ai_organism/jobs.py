"""Async background-jobs registry.

The ``jobs`` table buffers long-running tool invocations so that an agent's
turn doesn't block on shell exec / federation round-trip / etc. Tools opt in
by inspecting ``args.background == True``. The scheduler drains pending
jobs between agent turns (see :meth:`Scheduler._drain_jobs`).

Design notes (kept tiny on purpose):

* One table, one writer at a time (autocommit + we mark rows ``running``
  before invoking the tool). Even with concurrent tickers, ``UPDATE jobs
  SET status='running' WHERE id=? AND status='pending'`` keeps work
  exclusive.
* Failures are persisted; the agent gets the error text via ``jobs.poll``.
* Audit: enqueue + finish each emit ``write_audit`` rows so the chain
  reflects the deferred work.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any

from .db import connect
from .util import now_iso, write_audit


@dataclass
class Job:
    id: int
    ts: str
    agent_id: str
    tool: str
    args_json: str
    status: str
    result_json: str | None
    finished_ts: str | None
    kind: str | None

    @property
    def args(self) -> dict[str, Any]:
        try:
            return json.loads(self.args_json)
        except Exception:
            return {}

    @property
    def result(self) -> dict[str, Any] | None:
        if not self.result_json:
            return None
        try:
            return json.loads(self.result_json)
        except Exception:
            return None


def _row_to_job(row) -> Job:
    return Job(
        id=row["id"],
        ts=row["ts"],
        agent_id=row["agent_id"],
        tool=row["tool"],
        args_json=row["args_json"],
        status=row["status"],
        result_json=row["result_json"],
        finished_ts=row["finished_ts"],
        kind=row["kind"],
    )


class JobsRegistry:
    def __init__(self, db_path) -> None:
        self.db_path = db_path

    def enqueue(self, *, agent_id: str, tool: str, args: dict[str, Any],
                kind: str | None = None) -> int:
        ts = now_iso()
        payload = json.dumps(args, sort_keys=True, separators=(",", ":"))
        with connect(self.db_path) as c:
            cur = c.execute(
                "INSERT INTO jobs(ts,agent_id,tool,args_json,status,kind) "
                "VALUES (?,?,?,?,?,?)",
                (ts, agent_id, tool, payload, "pending", kind),
            )
            jid = int(cur.lastrowid)
            write_audit(c, event="job.enqueue", actor_id=agent_id,
                        payload={"job_id": jid, "tool": tool, "kind": kind})
        return jid

    def get(self, job_id: int) -> Job | None:
        with connect(self.db_path) as c:
            row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return _row_to_job(row) if row else None

    def list_for_agent(self, agent_id: str, *, limit: int = 20) -> list[Job]:
        with connect(self.db_path) as c:
            rows = c.execute(
                "SELECT * FROM jobs WHERE agent_id=? ORDER BY id DESC LIMIT ?",
                (agent_id, int(limit)),
            ).fetchall()
        return [_row_to_job(r) for r in rows]

    def claim_next(self) -> Job | None:
        """Atomically pick the oldest pending job and flip it to 'running'.

        Returns None if nothing pending. Safe under multiple drainers because
        the UPDATE is conditioned on status='pending'. The claiming pid is
        recorded so a crash mid-job can be swept (see sweep_orphaned_jobs).
        """
        with connect(self.db_path) as c:
            row = c.execute(
                "SELECT * FROM jobs WHERE status='pending' ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if not row:
                return None
            cur = c.execute(
                "UPDATE jobs SET status='running', pid=? "
                "WHERE id=? AND status='pending'",
                (os.getpid(), row["id"]),
            )
            if cur.rowcount != 1:
                return None
            row = c.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone()
        return _row_to_job(row)

    def sweep_orphaned(self) -> list[int]:
        """Fail every 'running' job whose claiming process is gone.

        Called at scheduler startup, mirroring
        :func:`~ai_organism.agent.recovery.sweep_crashed_turns`. A job is only
        swept when its pid is this process (so the *previous* run with this pid
        died — we hold no claims at startup) or the pid is no longer alive, so
        concurrent workers don't reap each other's in-flight jobs. Rows with no
        recorded pid predate the column and cannot belong to a live claimant of
        this version, so they are swept too.

        Returns the swept job ids. Without this, an agent's ``jobs.poll``
        reports 'running' forever for work that died with its worker.
        """
        from .agent.recovery import _pid_alive
        me = os.getpid()
        with connect(self.db_path) as c:
            rows = c.execute(
                "SELECT id, agent_id, tool, pid FROM jobs WHERE status='running'"
            ).fetchall()
            targets = [
                r for r in rows
                if r["pid"] is None or r["pid"] == me or not _pid_alive(r["pid"])
            ]
            if not targets:
                return []
            ts = now_iso()
            result = json.dumps(
                {"ok": False, "output": "worker died before the job finished; "
                                        "swept on restart — re-issue the call"},
                sort_keys=True, separators=(",", ":"))
            c.executemany(
                "UPDATE jobs SET status='failed', result_json=?, finished_ts=? "
                "WHERE id=?",
                [(result, ts, r["id"]) for r in targets],
            )
            for r in targets:
                write_audit(c, event="job.crashed", actor_id=r["agent_id"],
                            payload={"job_id": r["id"], "tool": r["tool"],
                                     "pid": r["pid"]})
        return [int(r["id"]) for r in targets]

    def finish(self, job_id: int, *, ok: bool, output: str) -> None:
        result = json.dumps({"ok": bool(ok), "output": output},
                            sort_keys=True, separators=(",", ":"))
        with connect(self.db_path) as c:
            c.execute(
                "UPDATE jobs SET status=?, result_json=?, finished_ts=? WHERE id=?",
                ("done" if ok else "failed", result, now_iso(), int(job_id)),
            )
            row = c.execute("SELECT agent_id, tool FROM jobs WHERE id=?",
                            (int(job_id),)).fetchone()
            if row:
                write_audit(c, event="job.finish", actor_id=row["agent_id"],
                            payload={"job_id": int(job_id), "tool": row["tool"],
                                     "ok": bool(ok)})

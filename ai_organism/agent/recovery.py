"""Crash recovery for mid-turn process kills.

Each call to `Runtime.run_turn` opens a `turn_runs` row with status='running'
*before* the LLM call, then closes it as 'done' or 'failed'. If the worker is
killed mid-turn, the row is left as 'running'. On the next process start, the
scheduler calls `sweep_crashed_turns` which re-classifies any orphan 'running'
rows as 'crashed' and writes an `audit_log` entry — so the Founder can see
exactly which turn was lost and the next start either retries (the agent will
just be picked again) or treats it as failed.

A `turn_runs` row is the *only* state written before the LLM call; no `turns`
row, no scheduler_state mutation, and no `episodic` log is committed until the
turn completes successfully. This keeps the company's books consistent: if it
isn't in `turns`, it didn't happen, and the orphan `turn_runs` is the receipt.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from ..db import connect
from ..util import now_iso, write_audit


class TurnRun:
    __slots__ = ("id", "agent_id")

    def __init__(self, id: int, agent_id: str) -> None:
        self.id = id
        self.agent_id = agent_id


def begin_turn(db_path: Path, agent_id: str) -> TurnRun:
    with connect(db_path) as c:
        cur = c.execute(
            "INSERT INTO turn_runs (agent_id, started_ts, status, pid) "
            "VALUES (?, ?, 'running', ?)",
            (agent_id, now_iso(), os.getpid()),
        )
        rid = cur.lastrowid
    return TurnRun(id=rid, agent_id=agent_id)


def finish_turn(db_path: Path, run: TurnRun, *, turn_id: int | None) -> None:
    with connect(db_path) as c:
        c.execute(
            "UPDATE turn_runs SET status='done', finished_ts=?, turn_id=? WHERE id=?",
            (now_iso(), turn_id, run.id),
        )


def fail_turn(db_path: Path, run: TurnRun, *, error: str) -> None:
    """Mark a turn run as failed and apply per-agent exponential backoff.

    Increments ``scheduler_state.consec_fail_turns`` and
    sets ``next_eligible_ts`` to ``now + 2**min(n,6)`` seconds (cap 64 s).
    The scheduler skips agents whose ``next_eligible_ts`` is in the future,
    so a broken tool / role doesn't starve the rest of the org.
    """
    import datetime as _dt
    from ..util import transaction as _tx
    with connect(db_path) as c:
        with _tx(c):
            c.execute(
                "UPDATE turn_runs SET status='failed', finished_ts=?, error=? WHERE id=?",
                (now_iso(), error[:2000], run.id),
            )
            row = c.execute(
                "SELECT consec_fail_turns FROM scheduler_state WHERE agent_id=?",
                (run.agent_id,),
            ).fetchone()
            n = (int(row["consec_fail_turns"]) if row else 0) + 1
            backoff_s = 2 ** min(n, 6)  # 2,4,8,16,32,64,64,...
            next_ts = (
                _dt.datetime.now(_dt.timezone.utc)
                + _dt.timedelta(seconds=backoff_s)
            ).isoformat(timespec="microseconds")
            c.execute(
                "UPDATE scheduler_state SET consec_fail_turns=?, next_eligible_ts=? "
                "WHERE agent_id=?",
                (n, next_ts, run.agent_id),
            )


def _pid_alive(pid: int | None) -> bool:
    """Best-effort liveness check that avoids new dependencies.

    Returns False for None/0/missing pids. On Unix uses os.kill(pid, 0); on
    Windows uses Win32 OpenProcess. A *permission* error means the process
    exists but isn't ours — treated as alive, so we never sweep a running
    peer's turn just because we can't inspect it.
    """
    if not pid:
        return False
    try:
        if os.name == "nt":
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h:
                # ERROR_ACCESS_DENIED (5) → the pid exists but is not inspectable;
                # assume alive. Anything else (e.g. invalid pid) → dead.
                return kernel32.GetLastError() == 5
            try:
                code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(h, ctypes.byref(code)) == 0:
                    return False
                return code.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(h)
        else:
            try:
                os.kill(int(pid), 0)
                return True
            except ProcessLookupError:
                return False           # no such process → dead
            except PermissionError:
                return True            # exists, owned by another user → alive
    except (OSError, ValueError, OverflowError):
        return False


def sweep_crashed_turns(db_path: Path) -> list[int]:
    """Mark every still-'running' turn_runs row whose pid is not alive as 'crashed'.

    Called at scheduler startup. Returns the list of turn_run ids that were
    re-classified, so callers can log a summary.

    Pid-aware. A row is only swept if (a) its pid is the current process
    (which means the *previous* run with this pid crashed, since we hold no
    open turn at startup), or (b) the pid is no longer alive on the host.
    This lets two concurrent `ai-organism run` processes coexist without trashing
    each other's in-flight turns.
    """
    me = os.getpid()
    with connect(db_path) as c:
        rows = c.execute(
            "SELECT id, agent_id, started_ts, pid FROM turn_runs WHERE status='running'"
        ).fetchall()
        if not rows:
            return []
        sweep_targets = []
        for r in rows:
            pid = r["pid"]
            if pid == me or not _pid_alive(pid):
                sweep_targets.append(r)
        if not sweep_targets:
            return []
        ids = [r["id"] for r in sweep_targets]
        ts = now_iso()
        c.executemany(
            "UPDATE turn_runs SET status='crashed', finished_ts=?, "
            "error='swept on restart' WHERE id=?",
            [(ts, rid) for rid in ids],
        )
        for r in sweep_targets:
            write_audit(
                c,
                event="turn.crashed",
                actor_id=r["agent_id"],
                payload={
                    "turn_run_id": r["id"],
                    "started_ts": r["started_ts"],
                    "pid": r["pid"],
                },
            )
    return ids


@contextmanager
def turn_run(db_path: Path, agent_id: str) -> Iterator[TurnRun]:
    """Context manager: open a turn_runs row, mark failed on any exception."""
    run = begin_turn(db_path, agent_id)
    try:
        yield run
    except BaseException as e:  # noqa: BLE001  -- includes KeyboardInterrupt
        fail_turn(db_path, run, error=f"{type(e).__name__}: {e}")
        raise

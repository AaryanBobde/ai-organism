"""Memory-inheritance marketplace.

When an agent is fired, their per-agent SQLite (`episodic.sqlite`) is moved
to `data/archive/<id>/` and an `memory_estates` row is opened with
`status='available'`. A successor agent (typically the one that fills the
fired agent's vacancy) can `adopt` the estate, which copies selected episodic
entries into the successor's own `episodic.sqlite`, prefixed with
`[inherited from <id>]` so the provenance is always visible.

The marketplace is **opt-in per company** via
`CompanyConfig.memory_marketplace_enabled` (default: False) — when disabled,
the archive flow does not open estates at all, so test suites for prior
phases are unaffected.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from ..db import connect
from ..memory import EpisodicMemory
from ..util import now_iso, transaction, write_audit


@dataclass
class Estate:
    id: int
    fired_agent_id: str
    role: str
    archived_ts: str
    archive_path: str | None
    status: str
    adopted_by: str | None
    adopted_ts: str | None
    sealed_ts: str | None


def open_estate(
    *,
    db_path: Path,
    fired_agent_id: str,
    role: str,
    archive_path: Path | None,
) -> int:
    with connect(db_path) as c:
        with transaction(c):
            cur = c.execute(
                "INSERT INTO memory_estates (fired_agent_id, role, archived_ts, archive_path, status) "
                "VALUES (?, ?, ?, ?, 'available')",
                (
                    fired_agent_id, role, now_iso(),
                    str(archive_path) if archive_path else None,
                ),
            )
            eid = int(cur.lastrowid or 0)
            write_audit(
                c, event="estate.opened", actor_id=None,
                payload={"estate_id": eid, "fired_agent_id": fired_agent_id,
                         "role": role,
                         "archive_path": str(archive_path) if archive_path else None},
            )
    return eid


def get_estate(db_path: Path, estate_id: int) -> Estate | None:
    with connect(db_path) as c:
        row = c.execute(
            "SELECT * FROM memory_estates WHERE id=?", (estate_id,)
        ).fetchone()
    return Estate(**dict(row)) if row else None


def list_estates(db_path: Path, *, status: str | None = "available",
                 limit: int = 50) -> list[Estate]:
    sql = "SELECT * FROM memory_estates"
    params: tuple = ()
    if status:
        sql += " WHERE status=?"
        params = (status,)
    sql += " ORDER BY id DESC LIMIT ?"
    with connect(db_path) as c:
        rows = c.execute(sql, (*params, limit)).fetchall()
    return [Estate(**dict(r)) for r in rows]


def seal_estate(*, db_path: Path, estate_id: int, reason: str = "") -> Estate | None:
    e = get_estate(db_path, estate_id)
    if e is None:
        return None
    if e.status != "available":
        return e
    with connect(db_path) as c:
        with transaction(c):
            c.execute(
                "UPDATE memory_estates SET status='sealed', sealed_ts=? WHERE id=?",
                (now_iso(), estate_id),
            )
            write_audit(
                c, event="estate.sealed", actor_id=None,
                payload={"estate_id": estate_id, "reason": reason[:200]},
            )
    return get_estate(db_path, estate_id)


def _read_archived_entries(archive_episodic: Path, *, mode: str) -> list[tuple[str, str, str | None, str]]:
    """Return list of (ts, kind, title, body) from the archived episodic db.

    `mode='full'`     -> all entries
    `mode='summary'`  -> kind='thought' only (skip raw tool outputs).
    """
    if not archive_episodic.exists():
        return []
    c = sqlite3.connect(archive_episodic)
    try:
        c.row_factory = sqlite3.Row
        if mode == "summary":
            rows = c.execute(
                "SELECT ts, kind, title, body FROM entries "
                "WHERE kind='thought' ORDER BY id ASC"
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT ts, kind, title, body FROM entries ORDER BY id ASC"
            ).fetchall()
    finally:
        c.close()
    return [(r["ts"], r["kind"], r["title"], r["body"]) for r in rows]


def adopt_estate(
    *,
    db_path: Path,
    paths,
    estate_id: int,
    by_agent_id: str,
    mode: str = "full",
) -> tuple[Estate, int]:
    """Copy episodic entries from the estate's archive into `by_agent_id`'s log.

    Returns (updated_estate, n_entries_copied).
    """
    if mode not in ("full", "summary"):
        raise ValueError(f"mode must be 'full' or 'summary', got {mode!r}")
    e = get_estate(db_path, estate_id)
    if e is None:
        raise ValueError(f"no such estate: {estate_id}")
    if e.status != "available":
        raise ValueError(f"estate {estate_id} is {e.status}, not available")

    # Resolve archive episodic db.
    if e.archive_path:
        archive_root = Path(e.archive_path)
    else:
        archive_root = paths.data_dir / "archive" / e.fired_agent_id
    archive_episodic = archive_root / "episodic.sqlite"
    entries = _read_archived_entries(archive_episodic, mode=mode)

    # Successor's episodic log.
    target_dir = paths.agent_dir(by_agent_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    em = EpisodicMemory(target_dir / "episodic.sqlite")
    prefix = f"[inherited from {e.fired_agent_id}]"
    copied = 0
    for ts, kind, title, body in entries:
        em.log(
            kind=f"inherited.{kind}",
            body=f"{prefix} {body}",
            title=f"{prefix} {title or ''}".strip(),
        )
        copied += 1

    with connect(db_path) as c:
        with transaction(c):
            c.execute(
                "UPDATE memory_estates SET status='adopted', adopted_by=?, adopted_ts=? "
                "WHERE id=? AND status='available'",
                (by_agent_id, now_iso(), estate_id),
            )
            write_audit(
                c, event="estate.adopted", actor_id=by_agent_id,
                payload={"estate_id": estate_id, "fired_agent_id": e.fired_agent_id,
                         "mode": mode, "entries": copied},
            )
    refreshed = get_estate(db_path, estate_id)
    assert refreshed is not None
    return refreshed, copied

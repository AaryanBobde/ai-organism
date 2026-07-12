"""Tiny shared utilities. Don't import anything heavy from here."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def now_iso() -> str:
    """UTC timestamp with microsecond precision; the canonical AI Organism time."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a block as a single SQLite transaction.

    `ai_organism.db.connect` uses isolation_level=None (autocommit). This wrapper
    forces an explicit BEGIN IMMEDIATE so multi-step writes (e.g. fire+archive
    +open-vacancy) commit or roll back together.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


# ---------------------------------------------------------------------------
# Tamper-evident audit log
# ---------------------------------------------------------------------------
#
# Each audit_log row stores `hash = sha256(prev_hash || canonical(row))`. On
# insert we read the most recent existing `hash` (or `""` if first row) and
# compute the new one inside the same transaction, so the chain is monotone
# even under concurrent writers (SQLite serializes transactions).
#
# `verify_audit_chain(db_path)` returns the first broken row (or None).

_GENESIS_HASH = "0" * 64


def _canonical_audit(ts: str, actor_id: str | None, event: str,
                     detail: str | None) -> str:
    return json.dumps(
        {"ts": ts, "actor_id": actor_id, "event": event, "detail": detail or ""},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    )


def _chain_hash(prev_hash: str, ts: str, actor_id: str | None, event: str,
                detail: str | None) -> str:
    canon = _canonical_audit(ts, actor_id, event, detail)
    return hashlib.sha256(
        (prev_hash + "|" + canon).encode("utf-8")
    ).hexdigest()


def write_audit(
    conn: sqlite3.Connection,
    *,
    event: str,
    actor_id: str | None,
    payload: dict[str, Any] | None = None,
    detail: str | None = None,
) -> int:
    """Append an audit_log row with a hash-chained receipt.

    `payload` (preferred) is JSON-serialized into the `detail` column.
    The new row's `prev_hash` is the last row's `hash` (or genesis); its
    `hash` is sha256(prev_hash || canonical(row)).

    The read-last-hash + insert must be atomic, or two concurrent writers can
    read the same `prev_hash` and fork the chain — which `verify_audit_chain`
    would later flag as tampering on otherwise-valid data. When the caller is
    already inside a transaction (e.g. via `transaction(...)`) we ride on it;
    otherwise we open a short BEGIN IMMEDIATE so the chain stays linear even
    across processes (SQLite serializes IMMEDIATE writers).
    """
    if payload is not None:
        body = json.dumps(payload, default=str, ensure_ascii=False, sort_keys=True)
    else:
        body = detail
    if conn.in_transaction:
        return _write_audit_row(conn, event=event, actor_id=actor_id, body=body)
    conn.execute("BEGIN IMMEDIATE")
    try:
        rid = _write_audit_row(conn, event=event, actor_id=actor_id, body=body)
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
    return rid


def _write_audit_row(
    conn: sqlite3.Connection, *, event: str, actor_id: str | None, body: str | None
) -> int:
    ts = now_iso()
    row = conn.execute(
        "SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1"
    ).fetchone()
    prev_hash = (row["hash"] if row and row["hash"] else _GENESIS_HASH)
    h = _chain_hash(prev_hash, ts, actor_id, event, body)
    cur = conn.execute(
        "INSERT INTO audit_log (ts, actor_id, event, detail, prev_hash, hash) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (ts, actor_id, event, body, prev_hash, h),
    )
    return int(cur.lastrowid or 0)


def read_audit_payload(detail: str | None) -> dict[str, Any] | str | None:
    """Inverse of `write_audit` — return a dict if the row was JSON, else raw."""
    if detail is None:
        return None
    s = detail.lstrip()
    if not s.startswith("{"):
        return detail
    try:
        return json.loads(detail)
    except json.JSONDecodeError:
        return detail


def verify_audit_chain(db_path: Path, *, strict_after_id: int = 0) -> dict[str, Any]:
    """Walk audit_log in id order; verify the integrity of every hashed row.

    Returns ``{ok, total, hashed, broken_id, reason}``. Unhashed legacy rows
    (no ``hash`` value) are tolerated as gaps; the next hashed row simply
    starts a new sub-chain rooted at genesis. Within each sub-chain every
    row's ``prev_hash`` must match the prior hashed row's ``hash`` and
    ``hash`` must equal ``sha256(prev_hash || canonical(row))``.

    When ``strict_after_id > 0``, any row with id greater
    than that and no ``hash`` value is reported as a break — this prevents
    silent insertion of unhashed rows after the chain has been "anchored"
    (see `ai-organism audit anchor`).
    """
    import sqlite3 as _sql
    conn = _sql.connect(db_path)
    conn.row_factory = _sql.Row
    try:
        rows = conn.execute(
            "SELECT id, ts, actor_id, event, detail, prev_hash, hash "
            "FROM audit_log ORDER BY id ASC"
        ).fetchall()
    finally:
        conn.close()
    total = len(rows)
    hashed = 0
    if total == 0:
        return {"ok": True, "total": 0, "hashed": 0, "broken_id": None, "reason": None}
    prev_hash = _GENESIS_HASH
    in_chain = False
    for r in rows:
        h = r["hash"]
        if not h:
            if strict_after_id and r["id"] > strict_after_id:
                return {"ok": False, "total": total, "hashed": hashed,
                        "broken_id": r["id"],
                        "reason": f"unhashed row past strict_after_id={strict_after_id}"}
            # legacy / non-hashed row — break sub-chain
            prev_hash = _GENESIS_HASH
            in_chain = False
            continue
        hashed += 1
        expected_prev = (r["prev_hash"] or _GENESIS_HASH)
        if in_chain and expected_prev != prev_hash:
            return {"ok": False, "total": total, "hashed": hashed,
                    "broken_id": r["id"], "reason": "prev_hash mismatch"}
        if not in_chain:
            # First hashed row of a (sub-)chain: prev_hash must be genesis.
            if expected_prev != _GENESIS_HASH:
                return {"ok": False, "total": total, "hashed": hashed,
                        "broken_id": r["id"],
                        "reason": "first hashed row has non-genesis prev_hash"}
        recomputed = _chain_hash(expected_prev, r["ts"], r["actor_id"], r["event"], r["detail"])
        if recomputed != h:
            return {"ok": False, "total": total, "hashed": hashed,
                    "broken_id": r["id"], "reason": "hash mismatch (row content modified)"}
        prev_hash = h
        in_chain = True
    return {"ok": True, "total": total, "hashed": hashed, "broken_id": None, "reason": None}


def merkle_root_audit(db_path: Path, *, from_id: int = 1,
                      to_id: int | None = None) -> tuple[str, int, int]:
    """Compute a Merkle-style anchor over hashed audit rows in [from_id..to_id].

    For business-grade audit, the Founder publishes the returned root_hash
    to an external sink (chat, GitHub gist, on-chain). Anyone can later
    re-derive it from the same DB and detect tampering. Returns
    ``(root_hash, actual_from, actual_to)``.
    """
    import sqlite3 as _sql
    conn = _sql.connect(db_path)
    conn.row_factory = _sql.Row
    try:
        sql = "SELECT id, hash FROM audit_log WHERE hash IS NOT NULL"
        params: list = []
        if from_id:
            sql += " AND id >= ?"
            params.append(int(from_id))
        if to_id:
            sql += " AND id <= ?"
            params.append(int(to_id))
        sql += " ORDER BY id ASC"
        rows = conn.execute(sql, tuple(params)).fetchall()
    finally:
        conn.close()
    if not rows:
        return (_GENESIS_HASH, 0, 0)
    leaves = [bytes.fromhex(r["hash"]) for r in rows]
    while len(leaves) > 1:
        nxt: list[bytes] = []
        for i in range(0, len(leaves), 2):
            left = leaves[i]
            right = leaves[i + 1] if i + 1 < len(leaves) else left
            nxt.append(hashlib.sha256(left + right).digest())
        leaves = nxt
    return (leaves[0].hex(), int(rows[0]["id"]), int(rows[-1]["id"]))


def db_path_for(p: Path) -> Path:
    return p

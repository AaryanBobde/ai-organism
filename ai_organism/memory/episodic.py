"""Per-agent searchable log: every observation, message, and tool call ever seen.

Backed by per-agent SQLite + FTS5.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

EPISODIC_SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS entries (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    kind      TEXT NOT NULL,
    title     TEXT,
    body      TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
    title, body, content='entries', content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS entries_ai AFTER INSERT ON entries BEGIN
  INSERT INTO entries_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
END;
CREATE TRIGGER IF NOT EXISTS entries_ad AFTER DELETE ON entries BEGIN
  INSERT INTO entries_fts(entries_fts, rowid, title, body) VALUES('delete', old.id, old.title, old.body);
END;
CREATE TRIGGER IF NOT EXISTS entries_au AFTER UPDATE ON entries BEGIN
  INSERT INTO entries_fts(entries_fts, rowid, title, body) VALUES('delete', old.id, old.title, old.body);
  INSERT INTO entries_fts(rowid, title, body) VALUES (new.id, new.title, new.body);
END;
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class EpisodicMemory:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(self.db_path)
        try:
            c.executescript(EPISODIC_SCHEMA)
        finally:
            c.close()

    def log(self, kind: str, body: str, title: str | None = None) -> int:
        c = sqlite3.connect(self.db_path)
        try:
            cur = c.execute(
                "INSERT INTO entries (ts, kind, title, body) VALUES (?, ?, ?, ?)",
                (_utc_now(), kind, title, body),
            )
            c.commit()
            return cur.lastrowid or 0
        finally:
            c.close()

    def recent(self, n: int = 20, kinds: list[str] | None = None) -> list[dict]:
        q = "SELECT id, ts, kind, title, body FROM entries"
        params: tuple = ()
        if kinds:
            q += f" WHERE kind IN ({','.join('?' * len(kinds))})"
            params = tuple(kinds)
        q += " ORDER BY id DESC LIMIT ?"
        c = sqlite3.connect(self.db_path)
        try:
            c.row_factory = sqlite3.Row
            rows = c.execute(q, (*params, n)).fetchall()
        finally:
            c.close()
        return [dict(r) for r in rows]

    def since(self, entry_id: int, limit: int = 60) -> list[dict]:
        """Entries with id > ``entry_id``, oldest-first (for consolidation)."""
        c = sqlite3.connect(self.db_path)
        try:
            c.row_factory = sqlite3.Row
            rows = c.execute(
                "SELECT id, ts, kind, title, body FROM entries "
                "WHERE id > ? ORDER BY id LIMIT ?",
                (int(entry_id), int(limit)),
            ).fetchall()
        finally:
            c.close()
        return [dict(r) for r in rows]

    def search(self, query: str, n: int = 10) -> list[dict]:
        safe = query.replace('"', '""')
        sql = (
            "SELECT e.id, e.ts, e.kind, e.title, e.body "
            "FROM entries_fts f JOIN entries e ON e.id = f.rowid "
            'WHERE entries_fts MATCH ? ORDER BY rank LIMIT ?'
        )
        c = sqlite3.connect(self.db_path)
        try:
            c.row_factory = sqlite3.Row
            rows = c.execute(sql, (f'"{safe}"', n)).fetchall()
        finally:
            c.close()
        return [dict(r) for r in rows]

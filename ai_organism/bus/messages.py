"""Persistent message bus over the central SQLite db."""
from __future__ import annotations

from pathlib import Path

from ..db import connect
from ..util import now_iso


KINDS = {
    "directive",
    "question",
    "report",
    "review",
    "review.request",
    "review.peer",
    "review.manager",
    "vote",
    "system",
    "escalation",
    "chat",
}


class MessageBus:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def send(
        self,
        *,
        sender_id: str | None,
        recipient_id: str | None,
        kind: str,
        body: str,
        subject: str | None = None,
        in_reply_to: int | None = None,
    ) -> int:
        if kind not in KINDS:
            raise ValueError(f"unknown kind: {kind}")
        with connect(self.db_path) as c:
            cur = c.execute(
                "INSERT INTO messages (ts, sender_id, recipient_id, kind, subject, body, in_reply_to) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (now_iso(), sender_id, recipient_id, kind, subject, body, in_reply_to),
            )
            return cur.lastrowid or 0

    def inbox(
        self,
        agent_id: str | None,
        *,
        since_id: int = 0,
        limit: int = 20,
    ) -> list[dict]:
        """Return messages for `agent_id` with id strictly greater than `since_id`."""
        with connect(self.db_path) as c:
            rows = c.execute(
                "SELECT id, ts, sender_id, recipient_id, kind, subject, body, in_reply_to "
                "FROM messages WHERE recipient_id IS ? AND id > ? "
                "ORDER BY id ASC LIMIT ?",
                (agent_id, since_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def cursor_for(self, agent_id: str) -> int:
        """Get the persisted last_seen_message_id for an agent."""
        with connect(self.db_path) as c:
            row = c.execute(
                "SELECT last_seen_message_id FROM scheduler_state WHERE agent_id=?",
                (agent_id,),
            ).fetchone()
        return int(row["last_seen_message_id"]) if row else 0

    def advance_cursor(self, agent_id: str, last_id: int) -> None:
        """Bump cursor; never goes backwards."""
        if last_id <= 0:
            return
        with connect(self.db_path) as c:
            c.execute(
                "UPDATE scheduler_state SET last_seen_message_id=? "
                "WHERE agent_id=? AND last_seen_message_id < ?",
                (last_id, agent_id, last_id),
            )

    def latest_id_for(self, agent_id: str | None) -> int:
        with connect(self.db_path) as c:
            row = c.execute(
                "SELECT COALESCE(MAX(id), 0) AS m FROM messages WHERE recipient_id IS ?",
                (agent_id,),
            ).fetchone()
        return int(row["m"])

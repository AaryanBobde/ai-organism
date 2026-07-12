"""Server-sent events for the live dashboard.

The dashboard and the worker are separate processes sharing SQLite, so
"push" here means: keep per-table id cursors, poll for new rows every
couple of seconds, and stream anything new as typed SSE events. One
`/events` connection replaces four independent htmx pollers as the
*immediacy* channel (the pollers stay, slowed down, as the fallback).

Event types → data:
  hello       {ok}                       sent immediately on connect
  lifecycle   {ts, icon, kind, text}     audit rows via lifecycle rendering
  escalation  {id, ts, sender, from_agent, subject, snippet}
  chat        {id, ts, sender, from_agent, subject, snippet}
  deliverable {id, ts, name, task_id, agent}
  approval    {id, ts, agent, tool}
  turn        {count, agent, ts}         aggregated per poll (won't flood)
Heartbeat comments (`: ping`) keep proxies from timing the stream out.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

from ..db import connect
from ..lifecycle import _INTERESTING, _name_map, _payload, _render

_BURST_LIMIT = 100  # max rows read per table per poll — bounds a huge backlog
_HEARTBEAT_EVERY_S = 15.0


def sse_format(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


_TABLES = {
    "audit": "audit_log",
    "messages": "messages",
    "artifacts": "artifacts",
    "approvals": "tool_approvals",
    "turns": "turns",
}


def init_cursors(db_path: Path) -> dict[str, int]:
    """Start from the current tails: a fresh connection only sees NEW events."""
    with connect(db_path) as c:
        return {
            key: int(c.execute(
                f"SELECT COALESCE(MAX(id), 0) AS n FROM {table}"
            ).fetchone()["n"])
            for key, table in _TABLES.items()
        }


def collect_updates(
    db_path: Path, cursors: dict[str, int]
) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, int]]:
    """One poll: everything new past the cursors, as (event, data) pairs."""
    out: list[tuple[str, dict[str, Any]]] = []
    cur = dict(cursors)
    with connect(db_path) as c:
        names = _name_map(c)

        def advance(key: str, table: str, rows: list) -> None:
            """Move the cursor past everything this poll examined.

            The queries filter (interesting events / kind='escalation' /
            status='pending'), so rows the filter dropped would be re-scanned
            forever if we only tracked returned ids. Under the burst limit we
            examined the whole table tail, so jump to MAX(id); at the limit
            there may be more matches, so only advance to the last returned row.
            """
            if rows:
                cur[key] = max(cur[key], int(rows[-1]["id"]))
            if len(rows) < _BURST_LIMIT:
                row = c.execute(
                    f"SELECT COALESCE(MAX(id), 0) AS n FROM {table}").fetchone()
                cur[key] = max(cur[key], int(row["n"]))

        audit_rows = c.execute(
            "SELECT id, ts, event, detail FROM audit_log "
            f"WHERE id > ? AND event IN ({','.join('?' for _ in _INTERESTING)}) "
            "ORDER BY id LIMIT ?",
            (cur["audit"], *_INTERESTING, _BURST_LIMIT),
        ).fetchall()
        for r in audit_rows:
            rendered = _render(r["event"], _payload(r["detail"]), names)
            if rendered is None:
                continue
            icon, kind, text = rendered
            out.append(("lifecycle", {
                "ts": r["ts"], "icon": icon, "kind": kind, "text": text}))
        advance("audit", "audit_log", audit_rows)

        msg_rows = c.execute(
            "SELECT id, ts, sender_id, kind, subject, body FROM messages "
            "WHERE id > ? AND kind IN ('escalation', 'chat') ORDER BY id LIMIT ?",
            (cur["messages"], _BURST_LIMIT),
        ).fetchall()
        for r in msg_rows:
            data = {
                "id": r["id"], "ts": r["ts"],
                "sender": ("Founder" if r["sender_id"] is None
                           else names.get(r["sender_id"], "an agent")),
                "from_agent": r["sender_id"] is not None,
                "subject": r["subject"] or "",
                "snippet": (r["body"] or "")[:140]}
            out.append(("escalation" if r["kind"] == "escalation" else "chat", data))
        advance("messages", "messages", msg_rows)

        art_rows = c.execute(
            "SELECT id, created_ts, name, task_id, agent_id "
            "FROM artifacts WHERE id > ? ORDER BY id LIMIT ?",
            (cur["artifacts"], _BURST_LIMIT),
        ).fetchall()
        for r in art_rows:
            out.append(("deliverable", {
                "id": r["id"], "ts": r["created_ts"], "name": r["name"],
                "task_id": r["task_id"],
                "agent": names.get(r["agent_id"], "an agent")}))
        advance("artifacts", "artifacts", art_rows)

        appr_rows = c.execute(
            "SELECT id, ts, agent_id, tool FROM tool_approvals "
            "WHERE id > ? AND status = 'pending' ORDER BY id LIMIT ?",
            (cur["approvals"], _BURST_LIMIT),
        ).fetchall()
        for r in appr_rows:
            out.append(("approval", {
                "id": r["id"], "ts": r["ts"],
                "agent": names.get(r["agent_id"], "an agent"),
                "tool": r["tool"]}))
        advance("approvals", "tool_approvals", appr_rows)

        turn_rows = c.execute(
            "SELECT id, ts, agent_id FROM turns WHERE id > ? ORDER BY id LIMIT ?",
            (cursors["turns"], _BURST_LIMIT),
        ).fetchall()
        if turn_rows:
            last = turn_rows[-1]
            cur["turns"] = max(cur["turns"], int(last["id"]))
            out.append(("turn", {
                "count": len(turn_rows), "ts": last["ts"],
                "agent": names.get(last["agent_id"], "an agent")}))
    return out, cur


async def event_stream(
    db_path: Path,
    *,
    poll_interval: float = 2.0,
    cycles: int | None = None,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncIterator[str]:
    """SSE body generator. `cycles` bounds the loop (tests / curl debugging)."""
    cursors = await asyncio.to_thread(init_cursors, db_path)
    yield "retry: 4000\n\n" + sse_format("hello", {"ok": True})
    since_heartbeat = 0.0
    n = 0
    while cycles is None or n < cycles:
        n += 1
        await asyncio.sleep(poll_interval)
        since_heartbeat += poll_interval
        if is_disconnected is not None and await is_disconnected():
            return
        try:
            events, cursors = await asyncio.to_thread(
                collect_updates, db_path, cursors)
        except Exception:  # noqa: BLE001 — a transient DB hiccup must not kill the stream
            events = []
        for event, data in events:
            yield sse_format(event, data)
        if events:
            since_heartbeat = 0.0
        elif since_heartbeat >= _HEARTBEAT_EVERY_S:
            since_heartbeat = 0.0
            yield ": ping\n\n"

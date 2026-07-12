"""Lifecycle feed — the organism's life events, in plain language.

Every meaningful thing that happens to the organism already lands in the
``audit_log`` (hires, fires, breeding, promotions, vacancies, waking/resting).
This module translates that machine log into a human, *biological* narrative —
"a cell was born", "a genome evolved to generation 4" — so the Founder can watch
the organism live rather than read a database.

Pure read. ``recent_events(db_path)`` returns display-ready dicts newest-first.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .db import connect
from .util import read_audit_payload

# Audit events we surface, in the order we query (newest-first overall). Anything
# not listed is treated as plumbing and hidden from the feed.
_INTERESTING = (
    "hire", "fire", "archive",
    "organism.breed", "genome.create",
    "promotion.applied",
    "vacancy.open", "vacancy.fill",
    "worker.started", "worker.stopped",
    "sleep.consolidated", "briefing.delivered",
    "habitat.pushed", "habitat.pr.opened", "habitat.pr.merged",
    "deliverable.published",
)


def _name_map(c) -> dict[str, str]:
    return {r["id"]: r["name"]
            for r in c.execute("SELECT id, name FROM agents").fetchall()}


def _payload(detail: Any) -> dict:
    p = read_audit_payload(detail)
    return p if isinstance(p, dict) else {}


def _render(event: str, payload: dict, names: dict[str, str]) -> tuple[str, str, str] | None:
    """Return (icon, kind, text) for a feed row, or None to hide it."""
    def nm(aid: str | None) -> str:
        if not aid:
            return "someone"
        return names.get(aid, aid)

    if event == "hire":
        who = payload.get("name") or nm(payload.get("agent_id"))
        role = payload.get("role", "agent")
        return ("🐣", "born", f"{who} was born into the org as a {role}")
    if event in ("fire", "archive"):
        who = nm(payload.get("agent_id"))
        reason = (payload.get("reason") or "").strip()
        tail = f" — {reason}" if reason else ""
        return ("🍂", "fired", f"{who} was let go{tail}")
    if event == "organism.breed":
        role = payload.get("role", "role")
        gid = payload.get("child_id")
        extra = f" (genome #{gid})" if gid else ""
        return ("🧬", "evolved", f"a new {role} genome was bred{extra}")
    if event == "genome.create":
        gen = payload.get("generation")
        role = payload.get("role", "role")
        if gen in (0, None):
            return None  # genesis is noise; breeding tells the evolution story
        return ("🧬", "evolved", f"{role} DNA evolved to generation {gen}")
    if event == "promotion.applied":
        who = nm(payload.get("agent_id"))
        kind = (payload.get("kind") or "").lower()
        if kind == "promote":
            return ("⬆️", "promoted", f"{who} was promoted")
        if kind == "demote":
            return ("⬇️", "demoted", f"{who} was demoted")
        if kind == "fire":
            return ("🍂", "fired", f"{who} was selected out")
        return ("✦", "review", f"{who} — {kind or 'review applied'}")
    if event == "vacancy.open":
        role = payload.get("role", "role")
        return ("🕳️", "vacancy", f"a {role} seat opened")
    if event == "vacancy.fill":
        who = nm(payload.get("agent_id") or payload.get("filled_by"))
        role = payload.get("role", "role")
        return ("🪑", "vacancy", f"{who} filled the {role} seat")
    if event == "sleep.consolidated":
        n = int(payload.get("lessons") or 0)
        if n <= 0:
            return None  # a dreamless nap is noise
        who = nm(payload.get("agent_id"))
        plural = "lesson" if n == 1 else "lessons"
        return ("💤", "dreamed", f"{who} slept and kept {n} {plural}")
    if event == "briefing.delivered":
        who = nm(payload.get("agent_id")) if payload.get("agent_id") else "the CEO"
        return ("📰", "briefed", f"{who} delivered the Founder's daily briefing")
    if event == "worker.started":
        return ("☀️", "woke", "the organism woke up")
    if event == "worker.stopped":
        return ("🌙", "rested", "the organism went to rest")
    if event == "habitat.pushed":
        branch = payload.get("branch") or "a work branch"
        return ("⬆️", "habitat", f"the organism pushed {branch} to the habitat")
    if event == "habitat.pr.opened":
        branch = payload.get("branch") or "a work branch"
        return ("⎇", "habitat", f"a pull request was opened from {branch}")
    if event == "habitat.pr.merged":
        pr = payload.get("pr")
        which = f"PR #{pr}" if pr else "a pull request"
        return ("🎉", "habitat", f"{which} passed its checks and was merged")
    if event == "deliverable.published":
        target = payload.get("target") or "a publish target"
        n = len(payload.get("files") or [])
        plural = "deliverable" if n == 1 else "deliverables"
        return ("📤", "habitat",
                f"{n or 'the'} {plural} of task {payload.get('task_id', '?')} "
                f"shipped to {target!r}")
    return None


def recent_events(db_path: Path | str, *, limit: int = 14) -> list[dict[str, Any]]:
    """Return up to ``limit`` lifecycle events, newest first.

    Each dict has: ``ts``, ``icon``, ``kind`` (a short class for styling), and
    ``text`` (the human sentence).
    """
    db_path = Path(db_path)
    limit = max(1, min(200, int(limit)))
    placeholders = ",".join("?" for _ in _INTERESTING)
    # Pull a generous window then filter/format in Python (some rows render to
    # None), so the caller still gets up to `limit` *visible* events.
    with connect(db_path) as c:
        names = _name_map(c)
        rows = c.execute(
            f"SELECT ts, event, detail FROM audit_log "
            f"WHERE event IN ({placeholders}) ORDER BY id DESC LIMIT ?",
            (*_INTERESTING, limit * 4),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        rendered = _render(r["event"], _payload(r["detail"]), names)
        if rendered is None:
            continue
        icon, kind, text = rendered
        out.append({"ts": r["ts"], "icon": icon, "kind": kind, "text": text})
        if len(out) >= limit:
            break
    return out

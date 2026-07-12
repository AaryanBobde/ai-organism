"""Human-in-the-loop tool-call approval gate.

Tools registered with `requires_approval=True` are not executed inline.
Instead, the runtime:
  1. Computes a stable hash of (agent_id, tool, args).
  2. Looks for a `tool_approvals` row matching the hash with status='approved'
     and not yet consumed (`result_json IS NULL`). If found, marks it
     consumed (writes the call's result into `result_json`) and lets the
     call run.
  3. Looks for a row with status='denied' (and not yet consumed) — refuses.
  4. Otherwise inserts a new pending row + escalates to the Founder, and
     returns a "queued for approval" notice to the agent.

The Founder reviews the queue through the CLI (`ai-organism approval list /
approve / deny`).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from ..bus import MessageBus
from ..db import connect
from ..util import now_iso, transaction, write_audit


def _stable_args_json(args: dict[str, Any]) -> str:
    """Canonical JSON for hashing — sorted keys, separators stripped."""
    return json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _approval_hash(agent_id: str, tool: str, args_json: str) -> str:
    h = hashlib.sha256()
    h.update(agent_id.encode("utf-8"))
    h.update(b"\x00")
    h.update(tool.encode("utf-8"))
    h.update(b"\x00")
    h.update(args_json.encode("utf-8"))
    return h.hexdigest()


def check_or_park(
    *,
    db_path: Path,
    bus: MessageBus | None,
    agent_id: str,
    tool: str,
    args: dict[str, Any],
) -> tuple[str, int | None]:
    """Decide whether a sensitive call may proceed.

    Returns one of:
      ('proceed', approval_id) — caller may run the tool. Caller is
        responsible for calling `mark_consumed(approval_id, result)` after
        the tool returns.
      ('queued',  approval_id) — a pending row was inserted (or already
        exists). Caller should NOT run the tool; return a "queued" notice.
      ('denied',  approval_id) — the Founder denied this call; caller
        should refuse.
    """
    args_json = _stable_args_json(args)
    h = _approval_hash(agent_id, tool, args_json)
    with connect(db_path) as c:
        with transaction(c):
            row = c.execute(
                "SELECT id, status, result_json FROM tool_approvals "
                "WHERE agent_id=? AND tool=? AND args_json=? "
                "ORDER BY id DESC LIMIT 1",
                (agent_id, tool, args_json),
            ).fetchone()
            if row is not None:
                aid = int(row["id"])
                status = row["status"]
                consumed = row["result_json"] is not None
                if status == "approved" and not consumed:
                    return ("proceed", aid)
                if status == "denied" and not consumed:
                    # Mark the denial as consumed so the agent gets one
                    # clean refusal and then can re-request.
                    c.execute(
                        "UPDATE tool_approvals SET result_json=? WHERE id=?",
                        (json.dumps({"refused": True, "ts": now_iso()}), aid),
                    )
                    return ("denied", aid)
                if status == "pending":
                    return ("queued", aid)
                # status in ('approved', 'denied') AND consumed → fresh
                # request: fall through and create a new pending row.
            # A new request for the same tool with DIFFERENT args means the
            # agent changed its mind — its older pending requests will never
            # be re-issued and would sit in the Founder's queue forever
            # (a real run left 4 "pending" rows for one piece of work).
            # Newest wins; a superseded call can always be re-requested.
            c.execute(
                "UPDATE tool_approvals SET status='superseded', decided_ts=?, "
                "decided_by='system', decision_note='superseded by a newer "
                "request from the same agent' "
                "WHERE agent_id=? AND tool=? AND status='pending'",
                (now_iso(), agent_id, tool),
            )
            cur = c.execute(
                "INSERT INTO tool_approvals "
                "(ts, agent_id, tool, args_json, status, rationale) "
                "VALUES (?, ?, ?, ?, 'pending', ?)",
                (now_iso(), agent_id, tool, args_json, f"sha256={h[:16]}"),
            )
            new_id = int(cur.lastrowid or 0)
            write_audit(
                c, event="approval.requested", actor_id=agent_id,
                payload={"approval_id": new_id, "tool": tool,
                         "args_hash": h[:16]},
            )
    if bus is not None:
        try:
            bus.send(
                sender_id=agent_id, recipient_id=None,
                kind="escalation",
                subject=f"approval requested: {tool}",
                body=(f"Agent {agent_id} requested approval for tool "
                      f"{tool!r} (approval #{new_id}). Args: "
                      f"{args_json[:300]}\n\n"
                      f"Run `ai-organism approval approve {new_id}` to allow, "
                      f"or `ai-organism approval deny {new_id}` to refuse."),
            )
        except Exception:  # noqa: BLE001
            pass
    return ("queued", new_id)


def notify_decision(
    *,
    bus: MessageBus,
    agent_id: str,
    approval_id: int,
    tool: str,
    decision: str,
    args_json: str = "",
    note: str = "",
) -> None:
    """Tell the agent its parked call was decided (best-effort, never raises).

    Without this the decision is invisible to the agent: with idle-skip
    scheduling (`schedule_idle_agents=False`, the config default) an agent
    with no unread mail and no open tasks is never scheduled again, so an
    approved call would sit unexecuted forever. The unread message makes the
    agent schedulable and tells it what to do. For approvals it carries the
    exact recorded arguments, because the approved row only matches a
    re-issue whose args hash identically — a paraphrased re-issue would just
    park a fresh request (approval ping-pong).
    """
    if decision == "approved":
        body = (
            f"Your approval request #{approval_id} for {tool} was GRANTED. "
            f"Re-issue the call this turn to execute it, using exactly these "
            f"arguments (verbatim — changed arguments need a new approval):\n"
            f"tool: {tool}\nargs: {args_json or '{}'}"
        )
    else:
        body = (
            f"Your approval request #{approval_id} for {tool} was DENIED."
            + (f" Founder's note: {note.strip()}" if note.strip() else "")
            + " Do not retry with the same arguments; adjust your approach "
              "or escalate with more context."
        )
    try:
        bus.send(
            sender_id=None, recipient_id=agent_id, kind="system",
            subject=f"approval #{approval_id} {decision}", body=body,
        )
    except Exception:  # noqa: BLE001 — notification must not break the decision
        pass


def mark_consumed(
    *,
    db_path: Path,
    approval_id: int,
    ok: bool,
    output: str,
) -> None:
    """Record the outcome of an approved tool call so it cannot be replayed."""
    with connect(db_path) as c:
        c.execute(
            "UPDATE tool_approvals SET result_json=? WHERE id=?",
            (json.dumps({"ok": bool(ok), "output": output[:2000],
                         "ts": now_iso()}), int(approval_id)),
        )

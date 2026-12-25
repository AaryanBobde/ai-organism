"""Built-in tools: memory.*, message.*, founder.escalate, task.*, review.*, fs.*, shell.exec."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

from ..reviews import ReviewStore
from ..tasks import TaskRegistry
from ..util import write_audit
from .sandbox import SandboxError, check_writable_name, resolve_in_workspace
from .tools import Tool, ToolContext, ToolResult


def _safe_int(raw: str | None, default: int) -> int:
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _resolve_agent(ctx: ToolContext, raw: str | None) -> tuple[str | None, str]:
    """An agent id from what a model wrote: the id, or the name in any case."""
    want = (raw or "").strip()
    if not want:
        return None, "no agent named"
    reg = getattr(ctx, "registry", None)
    if reg is None:
        return want, ""
    if reg.get(want) is not None:
        return want, ""
    active = reg.all_active()
    low = want.lower().lstrip("@")
    for a in active:
        if low in (a.id.lower(), a.name.lower()):
            return a.id, ""
    people = ", ".join(f"{a.id} ({a.role})" for a in active)
    return None, f"no agent called {want!r}. Active agents: {people}"


# Words models use for the message kinds that exist. Refusing these made a
# blocked engineer unable to say so ("unknown kind: status").
_KIND_ALIASES = {"status": "report", "update": "report", "info": "report",
                 "task": "directive", "request": "question", "feedback": "report"}


async def _memory_core_read(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    return ToolResult(True, ctx.core_memory.read() or "(empty)")


async def _memory_core_append(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    text = args.get("text") or args.get("_pos", "")
    if not text:
        return ToolResult(False, "missing 'text'")
    ok, msg = ctx.core_memory.append(text)
    return ToolResult(ok, msg)


async def _memory_core_compact(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    new = args.get("text") or args.get("_pos", "")
    if not new:
        return ToolResult(False, "missing 'text' (the new compacted core memory)")
    ctx.core_memory.write(new)
    return ToolResult(True, f"core memory rewritten ({len(new)} chars)")


async def _memory_search(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    q = args.get("query") or args.get("_pos", "")
    if not q:
        return ToolResult(False, "missing 'query'")
    n = _safe_int(args.get("n"), 5)
    hits = ctx.episodic.search(q, n=n)
    if not hits:
        return ToolResult(True, "(no matches)")
    lines = [f"- [{h['ts']}|{h['kind']}] {h['title'] or ''}: {h['body'][:200]}" for h in hits]
    return ToolResult(True, "\n".join(lines))


_MAX_BACK_AND_FORTH = 8


def _going_in_circles(ctx: ToolContext, other: str) -> bool:
    """Two agents that only write to each other wake each other forever, and
    each message is a paid turn."""
    paths = getattr(ctx, "paths", None)
    if paths is None:
        return False
    from ..db import connect
    with connect(paths.db_path) as c:
        n = c.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE "
            "((sender_id=? AND recipient_id=?) OR (sender_id=? AND recipient_id=?)) "
            "AND ts > MAX("
            "  COALESCE((SELECT MAX(updated_ts) FROM tasks), ''),"
            "  COALESCE((SELECT MAX(ts) FROM messages WHERE sender_id IS NULL), ''))",
            (ctx.agent_id, other, other, ctx.agent_id)).fetchone()["n"]
    return int(n) >= _MAX_BACK_AND_FORTH


async def _message_send(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    to = args.get("to")
    body = args.get("body") or args.get("_pos", "")
    kind = (args.get("kind") or "report").strip().lower()
    from ..bus.messages import KINDS
    if kind not in KINDS:
        kind = _KIND_ALIASES.get(kind, "report")
    subject = args.get("subject")
    if not body:
        return ToolResult(False, "missing 'body'")
    if (to or "").strip().lower() in ("", "founder"):
        recipient = None
    else:
        recipient, why = _resolve_agent(ctx, to)
        if recipient is None:
            return ToolResult(False, why)
        if recipient == ctx.agent_id:
            return ToolResult(False, "that is you; nothing was sent")
        if _going_in_circles(ctx, recipient):
            return ToolResult(False, (
                f"not sent: you and {recipient} have exchanged {_MAX_BACK_AND_FORTH} messages "
                "and no task has moved. Do the work, give it to someone else, drop it, or "
                "ask the Founder."))
    try:
        mid = ctx.bus.send(
            sender_id=ctx.agent_id,
            recipient_id=recipient,
            kind=kind,
            subject=subject,
            body=body,
        )
    except ValueError as e:
        return ToolResult(False, str(e))
    return ToolResult(True, f"sent message #{mid} to {recipient or 'founder'}")


async def _founder_escalate(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    body = args.get("body") or args.get("_pos", "")
    if not body:
        return ToolResult(False, "missing 'body'")
    mid = ctx.bus.send(
        sender_id=ctx.agent_id,
        recipient_id=None,
        kind="escalation",
        subject=(args.get("subject") or body.strip().splitlines()[0])[:120],
        body=body,
    )
    return ToolResult(True, f"escalated to founder as message #{mid}")


async def _founder_reply(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    """Conversational channel to the Founder (dashboard → Chat).

    Unlike founder.escalate this carries no stress semantics — it's how an
    agent answers the Founder's chat messages or asks a clarifying question.
    """
    body = args.get("body") or args.get("message") or args.get("_pos", "")
    if not body:
        return ToolResult(False, "missing 'body'")
    mid = ctx.bus.send(
        sender_id=ctx.agent_id,
        recipient_id=None,
        kind="chat",
        subject=(args.get("subject") or "").strip() or None,
        body=body,
    )
    return ToolResult(True, f"replied to founder in chat as message #{mid}")


async def _inbox_read(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    n = _safe_int(args.get("n"), 10)
    since = ctx.bus.cursor_for(ctx.agent_id)
    msgs = ctx.bus.inbox(ctx.agent_id, since_id=since, limit=n)
    if not msgs:
        return ToolResult(True, "(inbox empty)")
    from ..db import connect
    from .tools import defang
    with connect(ctx.paths.db_path) as c:
        partner = {r["message_id"] for r in c.execute(
            "SELECT message_id FROM federation_inbox WHERE message_id IS NOT NULL")}
    lines = []
    for m in msgs:
        text = f"{(m['subject'] or '').strip()} :: {m['body']}"
        who = m["sender_id"] or "founder"
        if m["id"] in partner:
            who, text = "a partner company", f"<untrusted>{defang(text)}</untrusted>"
        elif m["sender_id"]:
            text = defang(text)
        lines.append(f"#{m['id']} [{m['ts']}] from {who} ({m['kind']}): {text}")
    return ToolResult(True, "\n".join(lines))


async def _task_create(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    title = args.get("title") or args.get("_pos", "")
    if not title:
        return ToolResult(False, "missing 'title'")
    parent = args.get("parent") or None
    owner = ctx.agent_id
    if (args.get("owner") or "").strip().lower() not in ("", "self", "me"):
        owner, why = _resolve_agent(ctx, args.get("owner"))
        if owner is None:
            return ToolResult(False, f"task not created: {why}")
        if ctx.agent_id is not None and owner != ctx.agent_id:
            from ..org.authz import can_assign_task
            decision = can_assign_task(
                reg=ctx.registry, actor_id=ctx.agent_id,
                actor_role=getattr(ctx, "role_template", None),
                target_agent_id=owner, task_creator_id=None, task_owner_id=None)
            if not decision.allowed:
                return ToolResult(False, (
                    f"task not created: {decision.reason}. You can give tasks to "
                    "people below you in the company; ask others with message.send."))
    description = args.get("description")
    priority = _safe_int(args.get("priority"), 5)
    # Only the Founder (no actor_id) may opt a task out of evidence.
    raw_no_ev = (args.get("allow_no_evidence") or "").strip().lower()
    allow_no_evidence = raw_no_ev in ("1", "true", "yes")
    if allow_no_evidence and ctx.agent_id is not None:
        return ToolResult(False,
                          "allow_no_evidence may only be set by the Founder")
    verify_cmd = (args.get("verify_cmd") or "").strip() or None
    if verify_cmd and ctx.agent_id is not None:
        no = _verify_refused(ctx, verify_cmd)
        if no:
            return ToolResult(False, f"task not created: {no}")
    parent_no = _parent_refused(ctx, parent)
    if parent_no:
        return ToolResult(False, f"task not created: {parent_no}")
    bounty_req = max(0, _safe_int(args.get("bounty"), 0))
    economy_on = bool(getattr(ctx, "economy_enabled", False))
    try:
        rec = ctx.tasks.create(
            title=title, creator_id=ctx.agent_id,
            description=description, parent_id=parent,
            owner_id=owner, priority=priority,
            allow_no_evidence=allow_no_evidence,
            verify_cmd=verify_cmd,
        )
    except ValueError as e:
        return ToolResult(False, str(e))
    note = ""
    # Bounty: escrowed from an agent creator's own energy (clamped to what
    # they have — you can't promise energy you don't hold); the Founder mints.
    if bounty_req and not economy_on:
        note += " [economy disabled; bounty ignored]"
    elif bounty_req:
        from ..organism.economy import EnergyLedger
        ledger = EnergyLedger(ctx.paths.db_path,
                              seed_energy=int(getattr(ctx, "economy_seed", 20_000)))
        escrowed = ledger.escrow_bounty(ctx.agent_id, amount=bounty_req,
                                        task_id=rec.id)
        if escrowed > 0:
            ctx.tasks.set_bounty(rec.id, escrowed)
        if ctx.agent_id is None:
            note += f" [bounty {escrowed:,} minted by Founder]"
        elif escrowed < bounty_req:
            note += (f" [bounty clamped to {escrowed:,} — your balance "
                     f"couldn't cover {bounty_req:,}]")
        else:
            note += f" [bounty {escrowed:,} escrowed from your energy]"
    if owner and owner != ctx.agent_id:
        note += " [owner notified by the task itself; no message needed]"
        manual = _cannot_do_hands_on(ctx, owner)
        if manual:
            note += f" [NOTE: {manual}]"
    if verify_cmd:
        note += (" [verify_cmd set — closing 'done' runs it in the owner's "
                 "workspace; it earns eval credit only if the owner is not you]")
    return ToolResult(True,
                      f"created task {rec.id} (owner={owner}, parent={parent or '-'}){note}")


def _verify_refused(ctx: ToolContext, cmd: str) -> str:
    """Why an agent may not have ``cmd`` run unattended ('' = it may).

    verify_cmd runs when the task closes, with nobody asked. So agents may only
    set commands that they could also run without asking.
    """
    from .shell_policy import runs_without_approval
    allowed = getattr(ctx, "shell_auto_approve", None)
    if allowed is None or runs_without_approval(cmd, allowed):
        return ""
    names = ", ".join(allowed) or "none"
    return (f"verify_cmd runs without approval, so it may only use: {names}. "
            "The Founder can add programs to shell_auto_approve in company.yaml.")


def _parent_refused(ctx: ToolContext, parent: str | None) -> str:
    """Only the people responsible for a task may hang subtasks on it."""
    if not parent or ctx.agent_id is None:
        return ""
    rec = ctx.tasks.get(parent)
    if rec is None:
        return f"parent task {parent!r} not found"
    from ..org.authz import can_close_task
    ok = can_close_task(reg=ctx.registry, actor_id=ctx.agent_id,
                        actor_role=getattr(ctx, "role_template", None),
                        task_creator_id=rec.creator_id, task_owner_id=rec.owner_id)
    return "" if ok.allowed else f"{parent} is not yours, so you cannot add subtasks to it"


def _cannot_do_hands_on(ctx: ToolContext, agent_id: str) -> str:
    """Say so when a task goes to someone who can neither write files nor
    research — the mistake that used to strand a whole company."""
    reg, paths = getattr(ctx, "registry", None), getattr(ctx, "paths", None)
    rec = reg.get(agent_id) if reg else None
    if rec is None or paths is None:
        return ""
    from ..config import load_role_templates
    role = load_role_templates(paths.roles_dir).get(rec.role)
    if role is None or any(t.startswith(("fs.", "web.")) or t == "*" for t in role.tools):
        return ""
    return (f"{rec.id} ({rec.role}) has no file tools and can only delegate this. "
            "If the task is to produce files, give it to someone who has them")


async def _task_show(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    """Everything a reviewer needs: the request, the evidence, the files."""
    tid = args.get("id") or args.get("_pos", "")
    rec = ctx.tasks.get(tid) if tid else None
    if rec is None:
        return ToolResult(False, f"no such task: {tid}")
    from ..tasks.artifacts import ArtifactStore, is_textual
    store = ArtifactStore(ctx.paths.db_path, ctx.paths.deliverables_dir)
    files = store.list(task_id=tid)
    want = (args.get("file") or "").strip()
    if want:
        hit = next((f for f in files if want in (f.name, f.name.rsplit("/", 1)[-1])), None)
        if hit is None:
            return ToolResult(False, f"{tid} has no file {want!r}. Files: "
                                     + (", ".join(f.name for f in files) or "none"))
        if not is_textual(hit.content_type) and hit.content_type is not None:
            return ToolResult(True, f"{hit.name}: {hit.content_type}, "
                                    f"{hit.size_bytes:,} bytes (not text)")
        text = store.file_path(hit).read_text(encoding="utf-8", errors="replace")
        return ToolResult(True, _page(text, hit.name, args))
    lines = [f"{rec.id} [{rec.status}] {rec.title}",
             f"owner={rec.owner_id or '-'} created_by={rec.creator_id or 'founder'}"]
    if rec.description:
        lines.append(f"request:\n{rec.description}")
    lines.append(f"evidence: {rec.evidence_uri or 'none given'}")
    if rec.verify_cmd:
        lines.append(f"verify_cmd: {rec.verify_cmd}")
    lines.append("files: " + (", ".join(f"{f.name} ({f.size_bytes:,}B)" for f in files) or "none"))
    # Reviewers reported having checked files that they never opened. So what fits
    # is shown right away.
    room = _FS_PAGE_CHARS - 1_000
    unopened = []
    for f in sorted(files, key=lambda f: f.size_bytes):
        if (is_textual(f.content_type) or f.content_type is None) and f.size_bytes <= room:
            room -= f.size_bytes
            text = store.file_path(f).read_text(encoding="utf-8", errors="replace")
            lines.append(f"--- {f.name} ---\n{text}")
        else:
            unopened.append(f.name)
    if unopened:
        lines.append(f"NOT shown here: {', '.join(unopened)}. Open each with "
                     f"task.show id={tid} file=<name> before you judge it.")
    kids = ctx.tasks.list(parent_id=tid, limit=50)
    if kids:
        lines.append("subtasks: " + "; ".join(f"{k.id} [{k.status}] {k.title}" for k in kids))
    return ToolResult(True, "\n".join(lines))


_MAX_REOPENS = 3


async def _task_reopen(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    """Send finished work back with a reason. Creator or a manager above the owner."""
    tid = args.get("id") or args.get("_pos", "")
    reason = (args.get("reason") or args.get("body") or "").strip()
    rec = ctx.tasks.get(tid) if tid else None
    if rec is None:
        return ToolResult(False, f"no such task: {tid}")
    if not reason:
        return ToolResult(False, "missing 'reason': say exactly what is wrong or missing")
    if rec.status not in ("done", "abandoned"):
        return ToolResult(False, f"{tid} is still {rec.status}; message its owner instead")
    if rec.owner_id == ctx.agent_id:
        return ToolResult(False, "you own this task; create a new one for further work")
    from ..org.authz import can_close_task
    decision = can_close_task(
        reg=ctx.registry, actor_id=ctx.agent_id,
        actor_role=getattr(ctx, "role_template", None),
        task_creator_id=rec.creator_id, task_owner_id=rec.owner_id)
    if not decision.allowed:
        return ToolResult(False, f"forbidden: {decision.reason}")
    if rec.bounty:
        return ToolResult(False, "its bounty is already settled; create a follow-up task")
    try:
        n = ctx.tasks.reopen(tid, reason=reason, by=ctx.agent_id or "founder",
                             limit=_MAX_REOPENS)
    except ValueError as e:
        return ToolResult(False, str(e))
    if rec.owner_id:
        ctx.bus.send(sender_id=ctx.agent_id, recipient_id=rec.owner_id, kind="directive",
                     subject=f"Sent back: {rec.title}",
                     body=f"{tid} needs another pass: {reason}")
    return ToolResult(True, f"{tid} sent back to {rec.owner_id} "
                            f"({n} of {_MAX_REOPENS} times)")


def _can_run_code(ctx: ToolContext, agent_id: str) -> bool:
    """Does this agent's role have any tool that runs code? (Role files made by
    an older version may give interns files but no way to test them.)"""
    from ..config import load_role_templates
    from .tools import granted
    globs = list(getattr(ctx, "role_tools", None) or [])
    if agent_id != ctx.agent_id:
        rec = ctx.registry.get(agent_id)
        role = load_role_templates(ctx.paths.roles_dir).get(rec.role) if rec else None
        globs = role.tools if role else []
    return not globs or any(granted(t, globs) for t in ("shell.exec", "tests.run"))


def _undelivered(ctx: ToolContext, rec, args: dict[str, str]) -> str:
    """Names of workspace files written since the task was created ('' = none)."""
    from datetime import datetime
    evidence = (args.get("evidence") or args.get("evidence_uri") or "").strip()
    if getattr(ctx, "paths", None) is None or evidence.startswith(("http://", "https://")):
        return ""
    try:
        since = datetime.fromisoformat(rec.created_ts).timestamp()
    except ValueError:
        return ""
    ws = ctx.paths.workspace_dir(rec.owner_id or ctx.agent_id)
    names: list[str] = []
    for root, dirs, files in os.walk(ws):
        here = Path(root)
        # Skip caches, notes and git checkouts (those are delivered as PRs).
        dirs[:] = [d for d in dirs if not d.startswith((".", "__"))
                   and d != "node_modules" and not (here / d / ".git").exists()]
        for f in files:
            try:  # a link to nowhere, or a file removed meanwhile
                fresh = (here / f).stat().st_mtime >= since
            except OSError:
                continue
            if fresh and not f.startswith("."):
                names.append((here / f).relative_to(ws).as_posix())
    names.sort()
    return ", ".join(names[:6]) + (f" and {len(names) - 6} more" if len(names) > 6 else "")


def _parent_unattended(ctx: ToolContext, rec) -> bool:
    """May closing ``rec`` also close its parent?

    A parent used to close by itself with its last subtask, as 'done' if any
    subtask was done. That skipped its checks, and nobody looked at the whole.
    Now the parent's owner is woken to finish it; only a parent without an
    active owner still closes by itself.
    """
    if ctx.agent_id is None or not rec.parent_id:
        return True
    parent = ctx.tasks.get(rec.parent_id)
    owner = ctx.registry.get(parent.owner_id) if parent and parent.owner_id else None
    return owner is None or owner.status != "active"


def _report_closed(ctx: ToolContext, closed: list[str]) -> None:
    """Tell whoever asked for the work that it is finished.

    Nothing did this before: work could be done and its requester never woke up
    to look at it, so the Founder never heard back.
    """
    from ..tasks.artifacts import ArtifactStore
    store = ArtifactStore(ctx.paths.db_path, ctx.paths.deliverables_dir)
    for cid in closed:
        t = ctx.tasks.get(cid)
        if t is None:
            continue
        _wake_parent_owner(ctx, t)
        if t.creator_id == ctx.agent_id:
            continue
        if t.creator_id is not None and ctx.registry.get(t.creator_id) is None:
            continue
        files = ", ".join(f.name for f in store.list(task_id=cid)) or "none"
        body = (f"{cid} is {t.status}. Evidence: {t.evidence_uri or 'none given'}. "
                f"Files: {files}.")
        if t.creator_id is not None:
            body += (f" Look at it with task.show id={cid}, then pass it on, or send "
                     "it back with task.reopen.")
        try:
            ctx.bus.send(sender_id=t.owner_id if t.owner_id != t.creator_id else ctx.agent_id,
                         recipient_id=t.creator_id, kind="report",
                         subject=f"{'Done' if t.status == 'done' else 'Dropped'}: {t.title}"[:200],
                         body=body)
        except Exception:  # noqa: BLE001 - the close already happened
            continue


def _wake_parent_owner(ctx: ToolContext, t) -> None:
    """The last subtask closed: the parent's owner has the whole in hand now."""
    parent = ctx.tasks.get(t.parent_id) if t.parent_id else None
    if parent is None or parent.status in ("done", "abandoned") or not parent.owner_id:
        return
    kids = ctx.tasks.list(parent_id=parent.id, limit=200)
    if any(k.status in ("open", "in_progress") for k in kids):
        return
    # The owner gets a report of its own when it created the last subtask.
    if parent.owner_id in (ctx.agent_id, t.creator_id):
        return
    ctx.bus.send(sender_id=ctx.agent_id, recipient_id=parent.owner_id, kind="report",
                 subject=f"All subtasks closed: {parent.title}"[:200],
                 body=f"Every subtask of {parent.id} is closed. Check the results with "
                      f"task.tree and task.show, then close {parent.id}.")


async def _task_evaluate(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    """Sibling evaluation of a closed task.

    A peer (not the creator, not the owner) records an outcome score in
    [0.0, 1.0]. The KPI engine weights each done task by its eval_score
    (unevaluated tasks earn only half credit) so unverified
    `task.close done` patterns cannot game the leaderboard.
    """
    tid = args.get("id") or args.get("_pos", "")
    raw = args.get("score")
    if not tid or raw is None:
        return ToolResult(False, "need id=<task_id>, score=<0..1>")
    try:
        s = float(raw)
    except ValueError:
        return ToolResult(False, f"score must be a float (got {raw!r})")
    rec = ctx.tasks.get(tid)
    if rec is None:
        return ToolResult(False, f"no such task: {tid}")
    if rec.status not in ("done", "abandoned"):
        return ToolResult(False, f"task {tid} is {rec.status}; evaluate only after close")
    try:
        ctx.tasks.evaluate(tid, evaluator_id=ctx.agent_id, score=s)
    except ValueError as e:
        return ToolResult(False, str(e))
    return ToolResult(True,
                      f"evaluated task {tid} score={s:.2f} (evaluator={ctx.agent_id})")


async def _task_assign(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    tid = args.get("id") or args.get("_pos", "")
    to = args.get("to")
    if not tid or not to:
        return ToolResult(False, "missing 'id' and/or 'to'")
    # RBAC: consult role authority before mutating the org.
    rec = ctx.tasks.get(tid)
    if rec is None:
        return ToolResult(False, f"no such task: {tid}")
    from ..org.authz import can_assign_task
    to, why = _resolve_agent(ctx, to)
    if to is None:
        return ToolResult(False, why)
    decision = can_assign_task(
        reg=ctx.registry,
        actor_id=ctx.agent_id,
        actor_role=getattr(ctx, "role_template", None),
        target_agent_id=to,
        task_creator_id=rec.creator_id,
        task_owner_id=rec.owner_id,
    )
    if not decision.allowed:
        return ToolResult(False, f"forbidden: {decision.reason}")
    try:
        ctx.tasks.assign(tid, to)
    except ValueError as e:
        return ToolResult(False, str(e))
    return ToolResult(True, f"assigned {tid} to {to}")


async def _task_close(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    tid = args.get("id") or args.get("_pos", "")
    if not tid:
        return ToolResult(False, "missing 'id'")
    status = args.get("status", "done")
    if status not in ("done", "abandoned"):
        return ToolResult(False, "status must be 'done' or 'abandoned'")
    rec = ctx.tasks.get(tid)
    if rec is None:
        return ToolResult(False, f"no such task: {tid}")
    from ..org.authz import can_close_task
    decision = can_close_task(
        reg=ctx.registry,
        actor_id=ctx.agent_id,
        actor_role=getattr(ctx, "role_template", None),
        task_creator_id=rec.creator_id,
        task_owner_id=rec.owner_id,
    )
    if not decision.allowed:
        return ToolResult(False, f"forbidden: {decision.reason}")
    has_verifier = (
        status == "done"
        and bool(getattr(rec, "verify_cmd", None))
        and getattr(ctx, "auto_verify_enabled", True)
        # Verifying means running code. A company that may not run code (every
        # playground tenant) must not get to do it through this side door.
        and getattr(ctx, "shell_tools_enabled", True)
    )
    # Deliverables: validate `artifacts=` BEFORE anything can close, so a bad
    # path fails the whole call and the agent retries with the right one.
    # Files come from the OWNER's workspace (where the work lives), same as
    # the verifier. Copies happen only after the close succeeds.
    staged: list[tuple[Path, str]] = []  # (abs source, workspace-relative name)
    artifacts_arg = (args.get("artifacts") or "").strip()
    if status == "done" and ctx.agent_id is not None:
        if artifacts_arg.lower() in ("none", "-"):
            artifacts_arg = ""
        elif not artifacts_arg and getattr(ctx, "run_before_done", True):
            left = _undelivered(ctx, rec, args)
            if left:
                return ToolResult(False, (
                    f"task not closed: you changed {left} while working on it but listed "
                    "no artifacts, so nobody would receive them. Close again with "
                    "artifacts=<files to deliver>, or artifacts=none if they are scratch."))
    if artifacts_arg and status == "done":
        paths = getattr(ctx, "paths", None)
        if paths is None:
            return ToolResult(False, "no workspace available to read artifacts from")
        ws = paths.workspace_dir(rec.owner_id or ctx.agent_id)
        rels = [a.strip() for a in artifacts_arg.split(",") if a.strip()]
        max_count = int(getattr(ctx, "artifact_max_count", 10))
        max_bytes = int(getattr(ctx, "artifact_max_bytes", 2_000_000))
        if len(rels) > max_count:
            return ToolResult(
                False, f"too many artifacts ({len(rels)} > {max_count}); "
                       "attach the key deliverables only")
        for rel in rels:
            try:
                src = resolve_in_workspace(ws, rel)
            except SandboxError as e:
                return ToolResult(False, f"artifact rejected — task not closed: {e}")
            if not src.is_file():
                return ToolResult(
                    False, f"artifact not found — task not closed: {rel!r} "
                           "is not a file in the owner's workspace")
            size = src.stat().st_size
            if size > max_bytes:
                return ToolResult(
                    False, f"artifact too large — task not closed: {rel!r} "
                           f"is {size:,} bytes (max {max_bytes:,})")
            staged.append((src, src.relative_to(ws).as_posix()))
    # Evidence gate. A verifier or an attached artifact counts as evidence.
    if status == "done" and not rec.allow_no_evidence:
        evidence = (args.get("evidence") or args.get("evidence_uri") or "").strip()
        cfg_strict = getattr(ctx, "evidence_required", False)
        if cfg_strict and not evidence and not has_verifier and not staged:
            return ToolResult(
                False,
                "evidence_required=true: pass evidence=<uri> "
                "(file path, PR url, log id) or artifacts=<workspace files> "
                "to close 'done', or recreate the task with "
                "allow_no_evidence=true.",
            )
        if evidence:
            try:
                ctx.tasks.set_evidence(tid, evidence_uri=evidence)
            except Exception as e:  # noqa: BLE001
                return ToolResult(
                    False, f"failed to record evidence; task not closed: {e}"
                )
    not_run = ""
    # Delivered code must have been run since it last changed. A verifier below
    # does that itself; the Founder may close whatever they like.
    if (staged and not has_verifier and ctx.agent_id is not None
            and getattr(ctx, "run_before_done", True)
            and getattr(ctx, "shell_tools_enabled", True)):
        from ..tasks.proof import missing_proof
        todo = missing_proof(ctx.paths, rec.owner_id or ctx.agent_id, staged)
        if todo and _can_run_code(ctx, rec.owner_id or ctx.agent_id):
            return ToolResult(False, todo)
        if todo:  # refusing would leave the task open forever
            not_run = " [not run: this role has no tool that runs code; ask for a check]"
    # Auto-verification gate: the creator-authored check must pass before a
    # 'done' close is accepted.
    verify_note = ""
    if has_verifier:
        paths = getattr(ctx, "paths", None)
        if paths is None:
            return ToolResult(False, "no workspace available to run the verifier")
        from ..tasks.verify import run_verify_cmd
        workspace = paths.workspace_dir(rec.owner_id or ctx.agent_id)
        # A task from before this rule, or a program since taken off the list.
        no = _verify_refused(ctx, rec.verify_cmd) if rec.creator_id is not None else ""
        if no:
            return ToolResult(False, f"task not closed: {no}")
        vres = await run_verify_cmd(
            cmd=rec.verify_cmd,
            workspace=workspace,
            timeout=float(getattr(ctx, "verify_timeout", 60.0)),
            allowed_commands=list(getattr(ctx, "verify_allowed_commands", None) or []),
        )
        if not vres.ok:
            return ToolResult(
                False,
                f"verification FAILED — task {tid} not closed. Fix the work "
                f"and close again.\nverify_cmd: {rec.verify_cmd}\n{vres.output}",
            )
        # Sibling rule: credit only checks whose author is not the doer.
        if rec.creator_id is None or rec.creator_id != rec.owner_id:
            try:
                ctx.tasks.record_auto_eval(tid, score=vres.score)
            except ValueError as e:
                return ToolResult(False, f"verifier passed but scoring failed: {e}")
            verify_note = f" [verified ✓ eval_score={vres.score:.2f}]"
        else:
            verify_note = (" [verifier passed, no eval credit — you authored "
                           "your own check; a sibling task.evaluate can still "
                           "score it]")
        if not rec.evidence_uri and not (args.get("evidence") or args.get("evidence_uri")):
            ctx.tasks.set_evidence(tid, evidence_uri=f"verify:{rec.verify_cmd}")
    try:
        closed = ctx.tasks.close(tid, status=status, rollup=_parent_unattended(ctx, rec))
    except ValueError as e:
        return ToolResult(False, str(e))
    artifact_note = ""
    if staged and closed:
        from ..tasks.artifacts import ArtifactStore
        store = ArtifactStore(ctx.paths.db_path, ctx.paths.deliverables_dir)
        attached: list[str] = []
        failed: list[str] = []
        for src, rel_name in staged:
            try:
                store.attach(task_id=tid, agent_id=rec.owner_id or ctx.agent_id,
                             src=src, rel_name=rel_name)
                attached.append(rel_name)
            except (OSError, ValueError) as e:  # close already happened; report, don't undo
                failed.append(f"{rel_name} ({e})")
        if attached:
            artifact_note = f" [deliverables: {', '.join(attached)}]"
            fresh = ctx.tasks.get(tid)
            if fresh is not None and not fresh.evidence_uri:
                ctx.tasks.set_evidence(
                    tid, evidence_uri=f"artifact:{tid}/{attached[0]}")
        if failed:
            artifact_note += f" [failed to attach: {', '.join(failed)}]"
    # Economy: settle bounties on everything this close finished (the task
    # itself plus any parents the rollup closed). done → pay the owner;
    # abandoned → refund the creator's escrow.
    bounty_note = ""
    if closed and bool(getattr(ctx, "economy_enabled", False)):
        from ..organism.economy import EnergyLedger
        ledger = EnergyLedger(ctx.paths.db_path,
                              seed_energy=int(getattr(ctx, "economy_seed", 20_000)))
        for cid in closed:
            t = ctx.tasks.get(cid)
            if t is None or not t.bounty:
                continue
            bounty_note += ledger.settle_task(
                task_id=t.id, status=t.status, bounty=t.bounty,
                owner_id=t.owner_id, creator_id=t.creator_id)
    if closed and getattr(ctx, "bus", None) is not None and ctx.agent_id is not None:
        _report_closed(ctx, closed)
    if status == "done" and not getattr(ctx, "shell_tools_enabled", True) and staged:
        not_run = " [not run: this company may not run code]"
    return ToolResult(True,
                      f"closed: {', '.join(closed) if closed else '(no-op)'}"
                      f"{verify_note}{artifact_note}{bounty_note}{not_run}")


async def _task_list(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    owner = args.get("owner")
    if owner == "self":
        owner = ctx.agent_id
    parent = args.get("parent")
    status = args.get("status")
    rows = ctx.tasks.list(owner_id=owner, parent_id=parent, status=status, limit=_safe_int(args.get("n"), 20))
    if not rows:
        return ToolResult(True, "(no tasks)")
    lines = [
        f"- {t.id} [{t.status}] {t.title}  owner={t.owner_id or '-'}  parent={t.parent_id or '-'}"
        for t in rows
    ]
    return ToolResult(True, "\n".join(lines))


async def _task_tree(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    root = args.get("id") or args.get("_pos", "")
    if not root:
        return ToolResult(False, "missing 'id'")
    return ToolResult(True, ctx.tasks.tree(root))


def _parse_score(raw: str | None) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        f = float(raw)
    except ValueError:
        return None
    return max(0.0, min(1.0, f))


async def _review_manager(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    """Manager scores a direct report. Auth: caller must be reviewee.manager_id."""
    reviewee = args.get("to") or args.get("_pos", "")
    period = args.get("period") or getattr(ctx, "current_period", None)
    score = _parse_score(args.get("score"))
    if not reviewee or not period or score is None:
        return ToolResult(False, "need to=<agent_id>, period=<P####>, score=<0..1>")
    rec = ctx.registry.get(reviewee)
    if rec is None:
        return ToolResult(False, f"no such reviewee {reviewee}")
    if rec.manager_id != ctx.agent_id:
        return ToolResult(False, f"not the manager of {reviewee}")
    if ctx.reviews.reviewer_has_reviewed(
        reviewer_id=ctx.agent_id, reviewee_id=reviewee, period=period, kind="manager"
    ):
        return ToolResult(False, f"already submitted manager review for {reviewee} in {period}")
    rid = ctx.reviews.record(
        reviewer_id=ctx.agent_id, reviewee_id=reviewee, period=period,
        kind="manager", score=score, rubric=args.get("rubric"), notes=args.get("notes"),
    )
    return ToolResult(True, f"recorded manager review #{rid} for {reviewee} ({period})")


async def _review_peer(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    """Blinded peer review. Auth: caller and reviewee share a manager (siblings) and aren't self."""
    reviewee = args.get("to") or args.get("_pos", "")
    period = args.get("period") or getattr(ctx, "current_period", None)
    score = _parse_score(args.get("score"))
    if not reviewee or not period or score is None:
        return ToolResult(False, "need to=<agent_id>, period=<P####>, score=<0..1>")
    if reviewee == ctx.agent_id:
        return ToolResult(False, "cannot peer-review yourself")
    me = ctx.registry.get(ctx.agent_id)
    them = ctx.registry.get(reviewee)
    if me is None or them is None:
        return ToolResult(False, "reviewer or reviewee not found")
    if me.manager_id is None or me.manager_id != them.manager_id:
        return ToolResult(False, f"{reviewee} is not your peer (must share a manager)")
    if ctx.reviews.reviewer_has_reviewed(
        reviewer_id=ctx.agent_id, reviewee_id=reviewee, period=period, kind="peer"
    ):
        return ToolResult(False, f"already submitted peer review for {reviewee} in {period}")
    # Blinded: store reviewer_id=None on the row; we keep an audit_log mapping for accounting.
    rid = ctx.reviews.record(
        reviewer_id=None, reviewee_id=reviewee, period=period,
        kind="peer", score=score, rubric=args.get("rubric"), notes=args.get("notes"),
    )
    from ..db import connect
    with connect(ctx.paths.db_path) as c:
        write_audit(
            c, event="review.peer.blinded", actor_id=ctx.agent_id,
            payload={"review_id": rid, "reviewee": reviewee, "period": period},
        )
    return ToolResult(True, f"recorded blinded peer review #{rid} for {reviewee} ({period})")


# ---------- workspace-sandboxed fs.* + shell.exec ----------

_SHELL_DEFAULT_TIMEOUT = 15.0
_SHELL_MAX_TIMEOUT = 120.0
_FS_MAX_BYTES = 1_000_000  # 1 MB read/write cap
_FS_PAGE_CHARS = 10_000    # one fs.read; must stay under tool_output_max_chars

# shell.exec hardening — block these unless the role explicitly grants
# `shell.exec.unsafe` AND the call sets allow_shell=true. They enable command
# chaining, piping to other binaries, redirection, env interpolation, etc.
_SHELL_DANGEROUS_METACHARS = set(";|&`$<>")


def _shell_env(workspace) -> dict[str, str]:
    """Whitelisted env for shell.exec.

    On Windows, basic commands need ``SystemRoot``, ``COMSPEC``, ``PATHEXT``,
    ``USERPROFILE``, ``APPDATA``, ``LOCALAPPDATA`` — without these even
    ``cmd /c dir`` typically fails. Parent secrets are still excluded.
    """
    base = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(workspace),
        "TEMP": str(workspace),
        "TMP": str(workspace),
        "AI_ORGANISM_WORKSPACE": str(workspace),
    }
    if os.name == "nt":
        for k in ("SystemRoot", "COMSPEC", "PATHEXT",
                  "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                  "WINDIR", "OS", "PROCESSOR_ARCHITECTURE"):
            v = os.environ.get(k)
            if v is not None:
                base[k] = v
    return base


def _agent_workspace(ctx: ToolContext):
    if not getattr(ctx, "paths", None):
        return None
    return ctx.paths.workspace_dir(ctx.agent_id)


def _page(text: str, label: str, args: dict[str, str]) -> str:
    """The requested lines of ``text``, with a pointer to the rest.

    Tool results have a size limit. A file that does not fit used to be cut at
    500 characters without a word, so agents edited files they had not seen.
    """
    lines = text.splitlines(keepends=True)
    start = max(1, _safe_int(args.get("start"), 1))
    want = _safe_int(args.get("lines"), 0)
    if not text:
        return f"({label} is empty)"
    if start > len(lines):
        return f"({label} has only {len(lines)} lines)"
    out: list[str] = []
    size = 0
    for line in lines[start - 1:]:
        if (want and len(out) >= want) or (out and size + len(line) > _FS_PAGE_CHARS):
            break
        if len(line) > _FS_PAGE_CHARS:
            line = (f"{line[:_FS_PAGE_CHARS]}\n[line {start + len(out)} goes on for "
                    f"{len(line) - _FS_PAGE_CHARS:,} more characters, not shown]\n")
        out.append(line)
        size += len(line)
    last = start + len(out) - 1
    body = "".join(out)
    if start == 1 and last >= len(lines):
        return body
    note = f"[{label}: lines {start}-{last} of {len(lines)}"
    if last < len(lines):
        note += f"; continue with start={last + 1}"
    return f"{body}{'' if body.endswith(chr(10)) else chr(10)}{note}]"


async def _fs_read(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    rel = args.get("path") or args.get("_pos", "")
    if not rel:
        return ToolResult(False, "missing 'path'")
    ws = _agent_workspace(ctx)
    if ws is None:
        return ToolResult(False, "no workspace available")
    try:
        target = resolve_in_workspace(ws, rel)
    except SandboxError as e:
        return ToolResult(False, f"sandbox: {e}")
    if not target.exists():
        return ToolResult(False, f"no such file: {rel}")
    if not target.is_file():
        return ToolResult(False, f"not a regular file: {rel}")
    try:
        data = target.read_bytes()
    except OSError as e:
        return ToolResult(False, f"read failed: {e}")
    if len(data) > _FS_MAX_BYTES:
        truncated = True
        data = data[:_FS_MAX_BYTES]
        suffix = f"\n... [truncated to {_FS_MAX_BYTES} bytes]"
    else:
        truncated = False
        suffix = ""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        # A truncation boundary can split a multibyte char in an otherwise
        # valid UTF-8 file; drop the dangling bytes rather than rejecting.
        if truncated:
            text = data.decode("utf-8", errors="ignore")
        else:
            return ToolResult(False, f"file is not utf-8 text: {rel}")
    return ToolResult(True, _page(text, rel, args) + suffix)


async def _fs_append(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    """Add to the end of a file, so long files can be written in parts."""
    rel, text = args.get("path"), args.get("text")
    if not rel or text is None:
        return ToolResult(False, "need path=<rel>, text=...")
    ws = _agent_workspace(ctx)
    if ws is None:
        return ToolResult(False, "no workspace available")
    try:
        target = resolve_in_workspace(ws, rel)
    except SandboxError as e:
        return ToolResult(False, f"sandbox: {e}")
    old = ""
    if target.is_file():
        try:
            old = target.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as e:
            return ToolResult(False, f"cannot append to {rel}: {e}")
    return _write_exact(ctx, rel, old + _match_endings(text, old))


def _match_endings(text: str, existing: str) -> str:
    """Use the line endings the file already has."""
    if "\r\n" not in existing:
        return text
    return text.replace("\r\n", "\n").replace("\n", "\r\n")


def _write_exact(ctx: ToolContext, rel: str, text: str) -> ToolResult:
    """Write ``text`` byte for byte (no line-ending translation)."""
    ws = _agent_workspace(ctx)
    if len(text) > _FS_MAX_BYTES:
        return ToolResult(False, f"text exceeds {_FS_MAX_BYTES}-byte cap")
    try:
        target = resolve_in_workspace(ws, rel)
        check_writable_name(rel)
        check_writable_name(str(target.relative_to(ws)))
        if target == ws:
            return ToolResult(False, "cannot write the workspace root itself")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    except SandboxError as e:
        return ToolResult(False, f"sandbox: {e}")
    except OSError as e:
        return ToolResult(False, f"write failed: {e}")
    return ToolResult(True, f"wrote {len(text)} chars to {rel}")


async def _fs_edit(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    """Replace one exact passage, instead of resending the whole file."""
    rel, old, new = args.get("path"), args.get("old"), args.get("new")
    if not rel or not old or new is None:
        return ToolResult(False, "need path=<rel>, old=<exact text>, new=<replacement>")
    ws = _agent_workspace(ctx)
    if ws is None:
        return ToolResult(False, "no workspace available")
    try:
        target = resolve_in_workspace(ws, rel)
        text = target.read_bytes().decode("utf-8")
    except SandboxError as e:
        return ToolResult(False, f"sandbox: {e}")
    except (OSError, UnicodeDecodeError) as e:
        return ToolResult(False, f"cannot read {rel}: {e}")
    old, new = _match_endings(old, text), _match_endings(new, text)
    n = text.count(old)
    if n == 0:
        return ToolResult(False, f"nothing changed: that exact text is not in {rel}. "
                                 "Read the file and copy the passage, including its indentation.")
    if n > 1:
        return ToolResult(False, f"nothing changed: that text appears {n} times in {rel}. "
                                 "Include more surrounding lines so it matches once.")
    return _write_exact(ctx, rel, text.replace(old, new, 1))


async def _fs_write(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    rel = args.get("path")
    text = args.get("text")
    if not rel or text is None:
        return ToolResult(False, "need path=<rel>, text=...")
    if len(text) > _FS_MAX_BYTES:
        return ToolResult(False, f"text exceeds {_FS_MAX_BYTES}-byte cap")
    ws = _agent_workspace(ctx)
    if ws is None:
        return ToolResult(False, "no workspace available")
    try:
        target = resolve_in_workspace(ws, rel)
        check_writable_name(rel)
        check_writable_name(str(target.relative_to(ws)))
    except SandboxError as e:
        return ToolResult(False, f"sandbox: {e}")
    if target == ws:
        return ToolResult(False, "cannot write the workspace root itself")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    except OSError as e:
        return ToolResult(False, f"write failed: {e}")
    return ToolResult(True, f"wrote {len(text)} chars to {rel}")


async def _fs_list(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    rel = args.get("path") or args.get("_pos") or "."
    ws = _agent_workspace(ctx)
    if ws is None:
        return ToolResult(False, "no workspace available")
    try:
        target = resolve_in_workspace(ws, rel if rel != "." else "")
    except SandboxError as e:
        return ToolResult(False, f"sandbox: {e}")
    if not target.exists():
        return ToolResult(True, "(empty)")
    if not target.is_dir():
        return ToolResult(False, f"not a directory: {rel}")
    entries = []
    for child in sorted(target.iterdir()):
        kind = "d" if child.is_dir() else "f"
        size = child.stat().st_size if child.is_file() else 0
        entries.append(f"{kind} {child.name}{f' ({size}B)' if kind == 'f' else ''}")
    return ToolResult(True, "\n".join(entries) or "(empty)")


async def _shell_exec(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    if not getattr(ctx, "shell_tools_enabled", True):
        return ToolResult(False, "shell tools are disabled (shell_tools_enabled=false)")
    cmd = args.get("cmd") or args.get("_pos", "")
    if not cmd:
        return ToolResult(False, "missing 'cmd'")
    try:
        timeout = float(args.get("timeout") or _SHELL_DEFAULT_TIMEOUT)
    except ValueError:
        timeout = _SHELL_DEFAULT_TIMEOUT
    timeout = max(0.5, min(_SHELL_MAX_TIMEOUT, timeout))
    ws = _agent_workspace(ctx)
    if ws is None:
        return ToolResult(False, "no workspace available")

    # Default path is shell=False with shlex.split — shell
    # metacharacters embedded in argv are passed as literal strings to the
    # target program, so we don't need to scan for them. The opt-in
    # `allow_shell=true` path keeps full shell interpretation but requires
    # the role to grant `shell.exec.unsafe`.
    allow_shell = (args.get("allow_shell") or "").strip().lower() in ("1", "true", "yes")
    role_globs = []
    try:
        role_globs = list(getattr(ctx, "role_tools", None) or [])
    except Exception:  # noqa: BLE001
        role_globs = []
    if allow_shell:
        import fnmatch as _fn
        granted = any(_fn.fnmatch("shell.exec.unsafe", g) for g in role_globs)
        if not granted:
            return ToolResult(
                False,
                "allow_shell=true requires the role to grant 'shell.exec.unsafe'.",
            )
        # Granted: fall back to shell-mode execution (legacy behavior).
        env = _shell_env(ws)
        try:
            proc = await asyncio.create_subprocess_shell(
                cmd, cwd=str(ws), env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except (OSError, NotImplementedError) as e:
            return ToolResult(False, f"could not spawn shell: {e}")
    else:
        # Safe path: argv split via shlex; no shell interpretation. We use
        # posix=True so that quoted strings have their quotes stripped from
        # argv (required for subprocess_exec). Backslashes inside double
        # quotes are preserved, so Windows paths like "C:\\Users\\x" still
        # work when supplied quoted.
        import shlex as _shlex
        try:
            argv = _shlex.split(cmd, posix=True)
        except ValueError as e:
            return ToolResult(False, f"could not parse command: {e}")
        if not argv:
            return ToolResult(False, "empty command")
        from .shell_policy import resolve_program
        argv = resolve_program(argv)
        env = _shell_env(ws)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, cwd=str(ws), env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except (OSError, NotImplementedError, FileNotFoundError) as e:
            return ToolResult(False, f"could not spawn process: {e}")
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        return ToolResult(False, f"timed out after {timeout:.1f}s")
    out = (stdout or b"").decode("utf-8", errors="replace")
    err = (stderr or b"").decode("utf-8", errors="replace")
    if len(out) > _FS_MAX_BYTES:
        out = out[:_FS_MAX_BYTES] + "\n... [stdout truncated]"
    if len(err) > _FS_MAX_BYTES:
        err = err[:_FS_MAX_BYTES] + "\n... [stderr truncated]"
    body = f"exit={proc.returncode}\n--- stdout ---\n{out}"
    if err.strip():
        body += f"\n--- stderr ---\n{err}"
    if proc.returncode == 0:
        from ..tasks.proof import record_run
        record_run(ctx.paths, ctx.agent_id, cmd)
    return ToolResult(proc.returncode == 0, body)


def _shell_auto_ok(ctx: ToolContext, args: dict[str, str]) -> bool:
    from .shell_policy import runs_without_approval
    unsafe = (args.get("allow_shell") or "").strip().lower() in ("1", "true", "yes")
    return runs_without_approval(args.get("cmd") or args.get("_pos", ""),
                                 getattr(ctx, "shell_auto_approve", None),
                                 allow_shell=unsafe)


# ---------- Org tools: role.propose, memory.adopt, federation.send ----------


async def _role_propose(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    """Self-rewrite role yaml proposal. Author = caller. Founder approves."""
    new_yaml = args.get("yaml") or args.get("text") or args.get("_pos", "")
    rationale = args.get("rationale") or args.get("note")
    if not new_yaml:
        return ToolResult(False, "need yaml=... (full proposed role yaml)")
    role = args.get("role")
    me = ctx.registry.get(ctx.agent_id) if getattr(ctx, "registry", None) else None
    if me is None:
        return ToolResult(False, "agent not found")
    target_role = role or me.role
    if target_role != me.role:
        return ToolResult(False,
                          f"may only propose changes to your own role ({me.role!r})")
    paths = getattr(ctx, "paths", None)
    if paths is None:
        return ToolResult(False, "no paths in context")
    from ..org.role_proposals import ProposalError, create_proposal
    try:
        pid = create_proposal(
            db_path=paths.db_path, roles_dir=paths.roles_dir,
            agent_id=ctx.agent_id, role=target_role,
            new_yaml=new_yaml, rationale=rationale,
        )
    except ProposalError as e:
        return ToolResult(False, f"proposal rejected: {e}")
    return ToolResult(True,
                      f"role proposal #{pid} parked for Founder review (role={target_role})")


async def _memory_adopt(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    """Adopt a fired predecessor's episodic log into your own."""
    raw = args.get("estate_id") or args.get("id") or args.get("_pos", "")
    if not raw:
        return ToolResult(False, "need estate_id=<n>")
    try:
        eid = int(raw)
    except ValueError:
        return ToolResult(False, f"estate_id must be int (got {raw!r})")
    mode = args.get("mode") or "full"
    if mode not in ("full", "summary"):
        return ToolResult(False, "mode must be 'full' or 'summary'")
    paths = getattr(ctx, "paths", None)
    if paths is None:
        return ToolResult(False, "no paths in context")
    from ..org.estates import adopt_estate
    try:
        e, n = adopt_estate(
            db_path=paths.db_path, paths=paths, estate_id=eid,
            by_agent_id=ctx.agent_id, mode=mode,
        )
    except ValueError as ex:
        return ToolResult(False, str(ex))
    return ToolResult(True,
                      f"adopted estate #{eid} from {e.fired_agent_id} ({n} entries, mode={mode})")


async def _federation_send(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    """Send a directive to a federated peer. Auth: gated by role yaml globs."""
    peer_name = args.get("to") or args.get("peer")
    body = args.get("body") or args.get("_pos", "")
    subject = args.get("subject")
    if not peer_name or not body:
        return ToolResult(False, "need to=<peer_name>, body=...")
    paths = getattr(ctx, "paths", None)
    if paths is None:
        return ToolResult(False, "no paths in context")
    from ..org.federation import (
        FederationClient, get_peer, send_directive_via,
    )
    peer = get_peer(paths.db_path, peer_name)
    if peer is None:
        return ToolResult(False, f"no such peer: {peer_name}")
    transport = getattr(ctx, "federation_transport", None)
    if transport is not None:
        client = FederationClient(peer=peer,
                                   post=transport.get("post"),
                                   get=transport.get("get"))
    else:
        try:
            client = FederationClient.httpx(peer)
        except RuntimeError as e:
            return ToolResult(False, str(e))
    try:
        outbox_id, request_id, payload = send_directive_via(
            db_path=paths.db_path, peer=peer, body=body, subject=subject,
            client=client, sender_id=ctx.agent_id,
        )
    except Exception as e:  # noqa: BLE001
        return ToolResult(False, f"federation transport failed: {type(e).__name__}: {e}")
    if request_id is None:
        return ToolResult(False, f"peer rejected directive: {payload}")
    return ToolResult(True,
                      f"sent directive to peer={peer_name} (outbox #{outbox_id}, request_id={request_id})")


async def _jobs_poll(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    raw = args.get("id") or args.get("_pos") or ""
    try:
        jid = int(str(raw).strip())
    except (TypeError, ValueError):
        return ToolResult(False, "missing or non-integer 'id'")
    from ..jobs import JobsRegistry
    jr = JobsRegistry(ctx.paths.db_path)
    job = jr.get(jid)
    if job is None:
        return ToolResult(False, f"job #{jid} not found")
    if job.agent_id != ctx.agent_id:
        return ToolResult(False, "permission denied: that job is not yours")
    if job.status in ("pending", "running"):
        return ToolResult(True, f"job #{jid} status={job.status} (no result yet)")
    res = job.result or {}
    return ToolResult(bool(res.get("ok", False)),
                      f"job #{jid} status={job.status}: {res.get('output', '')}")


async def _jobs_list(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    n = _safe_int(args.get("n"), 10)
    from ..jobs import JobsRegistry
    jr = JobsRegistry(ctx.paths.db_path)
    rows = jr.list_for_agent(ctx.agent_id, limit=max(1, min(50, n)))
    if not rows:
        return ToolResult(True, "(no background jobs)")
    lines = [f"#{j.id} {j.tool} status={j.status} ts={j.ts}" for j in rows]
    return ToolResult(True, "\n".join(lines))


# ---------------------------------------------------------------------------
# Organism tools (skill cards, playbook, genome introspection)
# ---------------------------------------------------------------------------


def _agent_role(ctx: ToolContext) -> str | None:
    from ..db import connect as _connect
    with _connect(ctx.paths.db_path) as c:
        row = c.execute(
            "SELECT role FROM agents WHERE id=?", (ctx.agent_id,)
        ).fetchone()
    return row["role"] if row else None


async def _skill_search(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    from ..organism.skills import SkillStore
    role = _agent_role(ctx)
    if role is None:
        return ToolResult(False, "no role for this agent")
    query = (args.get("query") or args.get("_pos") or "").strip()
    n = _safe_int(args.get("n"), 5)
    store = SkillStore(ctx.paths.db_path)
    cards = (store.search(query, role=role, limit=max(1, min(20, n)))
             if query else store.recommend_for_role(role, top_k=max(1, min(20, n))))
    if not cards:
        return ToolResult(True, "(no skill cards yet for your role)")
    lines = []
    for c in cards:
        lines.append(
            f"#{c.id} {c.name} (fitness {c.fitness:.2f}, uses {c.uses}): "
            f"{c.precondition} -> "
            f"{(c.steps or '').splitlines()[0][:160] if c.steps else ''}"
        )
    return ToolResult(True, "\n".join(lines))


async def _skill_use(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    from ..organism.skills import SkillStore
    raw = args.get("id") or args.get("_pos") or ""
    try:
        sid = int(str(raw).strip())
    except (TypeError, ValueError):
        return ToolResult(False, "missing or non-integer 'id'")
    success_raw = (args.get("success") or "").strip().lower()
    if success_raw in ("1", "true", "yes", "ok"):
        success = True
    elif success_raw in ("0", "false", "no", "fail"):
        success = False
    else:
        success = None  # neutral telemetry; doesn't update success rate
    task_id = args.get("task") or None
    store = SkillStore(ctx.paths.db_path)
    card = store.get(sid)
    if card is None:
        return ToolResult(False, f"no such skill #{sid}")
    store.record_use(skill_id=sid, agent_id=ctx.agent_id,
                     task_id=task_id, success=success)
    return ToolResult(True,
                      f"recorded use of skill #{sid} ({card.name}); "
                      f"success={success}")


async def _skill_propose(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    from ..organism.skills import SkillStore, _slug
    role = _agent_role(ctx)
    if role is None:
        return ToolResult(False, "no role for this agent")
    name = (args.get("name") or "").strip()
    precondition = (args.get("precondition") or "").strip()
    steps = (args.get("steps") or "").strip()
    evidence = args.get("evidence") or None
    task_id = args.get("task") or None
    if not name or not steps:
        return ToolResult(False, "missing 'name' or 'steps'")
    # Anti-self-grade: require the agent to cite a *task they own* with
    # an eval_score from someone else, OR an evidence URI. This mirrors
    # the verifiable-outcomes gate at the source.
    if task_id is not None and not evidence:
        from ..db import connect as _connect
        with _connect(ctx.paths.db_path) as c:
            row = c.execute(
                "SELECT owner_id, evaluator_id, eval_score, evidence_uri "
                "FROM tasks WHERE id=?", (task_id,),
            ).fetchone()
        if row is None:
            return ToolResult(False, f"task {task_id} not found")
        if (row["evaluator_id"] is None
                or row["evaluator_id"] == row["owner_id"]
                or row["eval_score"] is None
                or float(row["eval_score"]) < 0.5):
            return ToolResult(
                False,
                "task lacks a sibling eval_score >= 0.5; "
                "cite an external 'evidence' URI or pick a verified task",
            )
        evidence = evidence or row["evidence_uri"]
    elif not evidence:
        return ToolResult(
            False,
            "skill.propose requires either a verified 'task' or 'evidence' URI",
        )
    card = SkillStore(ctx.paths.db_path).upsert(
        role=role, name=_slug(name),
        precondition=precondition or name,
        steps=steps, evidence_uri=evidence,
        source_task_id=task_id, source_agent_id=ctx.agent_id,
        fitness=0.5,
    )
    return ToolResult(True,
                      f"skill #{card.id} `{card.name}` proposed for role={role}")


async def _playbook_read(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    from ..organism.playbook import PlaybookStore
    role = _agent_role(ctx)
    if role is None:
        return ToolResult(False, "no role for this agent")
    pb = PlaybookStore(ctx.paths.db_path).get(role)
    if pb is None:
        return ToolResult(True, "(no playbook yet — run `ai-organism organism tick`)")
    return ToolResult(True, f"# Playbook v{pb.version}\n{pb.body_md}")


async def _genome_describe(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    from ..organism.genome import GenomeStore
    store = GenomeStore(ctx.paths.db_path)
    g = store.for_agent(ctx.agent_id)
    if g is None:
        return ToolResult(True, "(no genome assigned; running on legacy prompt)")
    lin = store.lineage(g.id)
    parents = sorted({p for c, p, _ in lin if c == g.id})
    children = sorted({c for c, p, _ in lin if p == g.id})
    return ToolResult(True,
                      f"genome #{g.id} role={g.role} gen={g.generation} "
                      f"status={g.status} fitness={g.fitness} "
                      f"parents={parents} children={children}\n\n"
                      f"{g.system_prompt}")


def register_builtin_tools(registry) -> None:
    registry.register(Tool("memory.core_read",     _memory_core_read,    "Read your core memory."))
    registry.register(Tool("memory.core_append",   _memory_core_append,  "Append a line to core memory. Args: text=..."))
    registry.register(Tool("memory.core_compact",  _memory_core_compact, "Replace core memory with a compacted version. Args: text=..."))
    registry.register(Tool("memory.search",        _memory_search,       "FTS over episodic log. Args: query=..., n=5"))
    registry.register(Tool("memory.adopt",         _memory_adopt,        "Adopt a fired predecessor's episodic log. Args: estate_id=<n>, mode=full|summary",
                           requires_approval=True))
    registry.register(Tool("message.send",         _message_send,        "Send a message. Args: to=<agent_id|founder>, kind=report|question|directive, subject=..., body=..."))
    registry.register(Tool("message.inbox",        _inbox_read,          "Read your inbox. Args: n=10"))
    registry.register(Tool("founder.escalate",     _founder_escalate,    "Send a question to the human Founder. Args: body=..."))
    registry.register(Tool("founder.reply",        _founder_reply,       "Reply to the Founder in the chat thread (no escalation semantics). Args: body=... — if the Founder's request is ambiguous, ask ONE clarifying question."))
    registry.register(Tool("task.create",          _task_create,         "Create a task and notify its owner. Args: title=..., description=<everything the owner needs>, owner=<agent_id, default you>, parent=<task_id?>, priority=5, verify_cmd=<check command?> (auto-run in the owner's workspace when the task closes 'done'), bounty=<energy?> (escrowed from YOUR energy; paid to the owner on 'done')"))
    registry.register(Tool("task.assign",          _task_assign,         "Assign a task. Args: id=<task_id>, to=<agent_id>"))
    registry.register(Tool("task.close",           _task_close,          "Close a task. Args: id=<task_id>, status=done|abandoned, evidence=<uri?>, artifacts=<comma-separated workspace files to publish as deliverables?>. If the task has a verify_cmd, it must pass before 'done' is accepted."))
    registry.register(Tool("task.evaluate",        _task_evaluate,       "Sibling outcome evaluation (peers only, not creator/owner). Args: id=<task_id>, score=<0..1>"))
    registry.register(Tool("task.list",            _task_list,           "List tasks. Args: owner=self|<id>, parent=<id?>, status=open|in_progress|done|abandoned"))
    registry.register(Tool("task.show",            _task_show,           "See a task's request, evidence and delivered files (small ones in full). Args: id=<task_id>, file=<name?> to open one file, start=<line?>, lines=<n?>"))
    registry.register(Tool("task.reopen",          _task_reopen,         "Send finished work back to its owner. Args: id=<task_id>, reason=<what is wrong or missing>"))
    registry.register(Tool("task.tree",            _task_tree,           "Render a task tree. Args: id=<root_task_id>"))
    registry.register(Tool("review.manager",       _review_manager,      "Manager scores a direct report. Args: to=<agent_id>, period=<P####>, score=<0..1>, rubric=..., notes=..."))
    registry.register(Tool("review.peer",          _review_peer,         "Blinded peer review (sibling only). Args: to=<agent_id>, period=<P####>, score=<0..1>, rubric=..., notes=..."))
    registry.register(Tool("fs.read",              _fs_read,             "Read a file in your workspace. Args: path=<rel>, start=<line?>, lines=<n?>"))
    registry.register(Tool("fs.write",             _fs_write,            "Write a file inside your workspace (creates parents). Args: path=<rel>, text=..."))
    registry.register(Tool("fs.append",            _fs_append,           "Add text to the end of a file; use it to write a long file in parts. Args: path=<rel>, text=..."))
    registry.register(Tool("fs.edit",              _fs_edit,             "Replace one exact passage in a file. Args: path=<rel>, old=<exact text>, new=<replacement>"))
    registry.register(Tool("fs.list",              _fs_list,             "List files/dirs inside your workspace. Args: path=<rel?>"))
    registry.register(Tool("shell.exec",           _shell_exec,          "Run one program in your workspace (no pipes or &&). Args: cmd=..., timeout=15. Python, pytest and node run at once; other programs wait for the Founder's approval.",
                           requires_approval=True, supports_background=True,
                           auto_approve=_shell_auto_ok))
    registry.register(Tool("role.propose",         _role_propose,        "Propose a self-rewrite of your role yaml (Founder-approved). Args: yaml=..., rationale=...",
                           requires_approval=True))
    registry.register(Tool("federation.send",      _federation_send,     "Send a directive to a federated peer. Args: to=<peer_name>, body=..., subject=...",
                           requires_approval=True, supports_background=True))
    # Async jobs: poll/list interface to the `jobs` table.
    registry.register(Tool("jobs.poll",            _jobs_poll,           "Check status of a background job. Args: id=<n>"))
    registry.register(Tool("jobs.list",            _jobs_list,           "List your recent background jobs. Args: n=10"))
    # Organism: skill cards, playbook, genome introspection.
    registry.register(Tool("skill.search",         _skill_search,        "Search the skill library for your role. Args: query=..., n=5"))
    registry.register(Tool("skill.use",            _skill_use,           "Record that you used a skill (and whether it worked). Args: id=<n>, success=true|false, task=<task_id?>"))
    registry.register(Tool("skill.propose",        _skill_propose,       "Propose a new skill card from a verified win. Args: name=..., precondition=..., steps=..., evidence=<uri?>, task=<task_id?>"))
    registry.register(Tool("playbook.read",        _playbook_read,       "Read your role's current playbook (markdown)."))
    registry.register(Tool("genome.describe",      _genome_describe,     "Describe your assigned genome (sections + lineage)."))
    # Web research (read-only, SSRF-guarded; gated by role yaml "web.*").
    from .web_tools import register_web_tools
    register_web_tools(registry)
    # Domain pack tools (gated by role yaml globs; always registered).
    from ..packs import register_all_pack_tools
    register_all_pack_tools(registry)
    # Habitat: the real git repository the company maintains (gated by role
    # yaml "repo.*"/"pr.*"/"habitat.*"; push + PR are HITL-approved).
    # Registered AFTER the packs on purpose: the software pack's offline
    # `repo.commit` simulation promised "a production pack can swap in live
    # implementations without changing how agents call them" — this is that
    # swap. With no habitat configured, the real tool delegates back to the
    # pack simulation, so pack-only companies are unchanged.
    from .repo_tools import register_repo_tools
    register_repo_tools(registry)
    # Publishing habitats: ship frozen deliverables to Founder-declared
    # folders/webhooks (gated by "task.*"; webhooks also need trusted: true).
    from .publish_tools import register_publish_tools
    register_publish_tools(registry)

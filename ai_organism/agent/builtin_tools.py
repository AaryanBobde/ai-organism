"""Built-in tools: memory.*, message.*, founder.escalate, task.*, review.*, fs.*, shell.exec."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

from ..reviews import ReviewStore
from ..tasks import TaskRegistry
from ..util import write_audit
from .sandbox import SandboxError, resolve_in_workspace
from .tools import Tool, ToolContext, ToolResult


def _safe_int(raw: str | None, default: int) -> int:
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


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


async def _message_send(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    to = args.get("to")
    body = args.get("body") or args.get("_pos", "")
    kind = args.get("kind", "report")
    subject = args.get("subject")
    if not body:
        return ToolResult(False, "missing 'body'")
    recipient = None if (to in (None, "", "founder")) else to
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
    return ToolResult(True, f"sent message #{mid} to {to or 'founder'}")


async def _founder_escalate(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    body = args.get("body") or args.get("_pos", "")
    if not body:
        return ToolResult(False, "missing 'body'")
    mid = ctx.bus.send(
        sender_id=ctx.agent_id,
        recipient_id=None,
        kind="escalation",
        subject="ESCALATION",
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
    lines = [
        f"#{m['id']} [{m['ts']}] from {m['sender_id'] or 'founder'} ({m['kind']}): "
        f"{(m['subject'] or '').strip()} :: {m['body'][:300]}"
        for m in msgs
    ]
    return ToolResult(True, "\n".join(lines))


async def _task_create(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    title = args.get("title") or args.get("_pos", "")
    if not title:
        return ToolResult(False, "missing 'title'")
    parent = args.get("parent") or None
    owner = args.get("owner") or ctx.agent_id
    description = args.get("description")
    priority = _safe_int(args.get("priority"), 5)
    # Only the Founder (no actor_id) may opt a task out of evidence.
    raw_no_ev = (args.get("allow_no_evidence") or "").strip().lower()
    allow_no_evidence = raw_no_ev in ("1", "true", "yes")
    if allow_no_evidence and ctx.agent_id is not None:
        return ToolResult(False,
                          "allow_no_evidence may only be set by the Founder")
    verify_cmd = (args.get("verify_cmd") or "").strip() or None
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
    if verify_cmd:
        note += (" [verify_cmd set — closing 'done' runs it in the owner's "
                 "workspace; it earns eval credit only if the owner is not you]")
    return ToolResult(True,
                      f"created task {rec.id} (owner={owner}, parent={parent or '-'}){note}")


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
    )
    # Deliverables: validate `artifacts=` BEFORE anything can close, so a bad
    # path fails the whole call and the agent retries with the right one.
    # Files come from the OWNER's workspace (where the work lives), same as
    # the verifier. Copies happen only after the close succeeds.
    staged: list[tuple[Path, str]] = []  # (abs source, workspace-relative name)
    artifacts_arg = (args.get("artifacts") or "").strip()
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
    # Auto-verification gate: the creator-authored check must pass before a
    # 'done' close is accepted.
    verify_note = ""
    if has_verifier:
        paths = getattr(ctx, "paths", None)
        if paths is None:
            return ToolResult(False, "no workspace available to run the verifier")
        from ..tasks.verify import run_verify_cmd
        workspace = paths.workspace_dir(rec.owner_id or ctx.agent_id)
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
        closed = ctx.tasks.close(tid, status=status)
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
    return ToolResult(True,
                      f"closed: {', '.join(closed) if closed else '(no-op)'}"
                      f"{verify_note}{artifact_note}{bounty_note}")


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
    return ToolResult(True, text + suffix)


async def _fs_write(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    rel = args.get("path")
    text = args.get("text")
    if not rel or text is None:
        return ToolResult(False, "need path=<rel>, text=...")
    if "\\n" in text and "\n" not in text:
        # The tool-call DSL is one shlex line, so a model writing a multiline
        # file can only say text="line1\nline2" — and shlex keeps that
        # backslash literally. A file whose every "newline" is the two
        # characters \ n is never what anyone meant (it shipped in a real
        # PR); unescape the common sequences when no real newline is present.
        text = (text.replace("\\r\\n", "\n").replace("\\n", "\n")
                    .replace("\\t", "\t"))
    if len(text) > _FS_MAX_BYTES:
        return ToolResult(False, f"text exceeds {_FS_MAX_BYTES}-byte cap")
    ws = _agent_workspace(ctx)
    if ws is None:
        return ToolResult(False, "no workspace available")
    try:
        target = resolve_in_workspace(ws, rel)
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
    return ToolResult(proc.returncode == 0, body)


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
    registry.register(Tool("message.send",         _message_send,        "Send a message. Args: to=<agent_id|founder>, kind=..., subject=..., body=..."))
    registry.register(Tool("message.inbox",        _inbox_read,          "Read your inbox. Args: n=10"))
    registry.register(Tool("founder.escalate",     _founder_escalate,    "Send a question to the human Founder. Args: body=..."))
    registry.register(Tool("founder.reply",        _founder_reply,       "Reply to the Founder in the chat thread (no escalation semantics). Args: body=... — if the Founder's request is ambiguous, ask ONE clarifying question."))
    registry.register(Tool("task.create",          _task_create,         "Create a task. Args: title=..., description=..., parent=<task_id?>, owner=<agent_id?>, priority=5, verify_cmd=<check command?> (auto-run in the owner's workspace when the task closes 'done'), bounty=<energy?> (escrowed from YOUR energy; paid to the owner on 'done')"))
    registry.register(Tool("task.assign",          _task_assign,         "Assign a task. Args: id=<task_id>, to=<agent_id>"))
    registry.register(Tool("task.close",           _task_close,          "Close a task. Args: id=<task_id>, status=done|abandoned, evidence=<uri?>, artifacts=<comma-separated workspace files to publish as deliverables?>. If the task has a verify_cmd, it must pass before 'done' is accepted."))
    registry.register(Tool("task.evaluate",        _task_evaluate,       "Sibling outcome evaluation (peers only, not creator/owner). Args: id=<task_id>, score=<0..1>"))
    registry.register(Tool("task.list",            _task_list,           "List tasks. Args: owner=self|<id>, parent=<id?>, status=open|in_progress|done|abandoned"))
    registry.register(Tool("task.tree",            _task_tree,           "Render a task tree. Args: id=<root_task_id>"))
    registry.register(Tool("review.manager",       _review_manager,      "Manager scores a direct report. Args: to=<agent_id>, period=<P####>, score=<0..1>, rubric=..., notes=..."))
    registry.register(Tool("review.peer",          _review_peer,         "Blinded peer review (sibling only). Args: to=<agent_id>, period=<P####>, score=<0..1>, rubric=..., notes=..."))
    registry.register(Tool("fs.read",              _fs_read,             "Read a file inside your workspace. Args: path=<rel>"))
    registry.register(Tool("fs.write",             _fs_write,            "Write a file inside your workspace (creates parents). Args: path=<rel>, text=..."))
    registry.register(Tool("fs.list",              _fs_list,             "List files/dirs inside your workspace. Args: path=<rel?>"))
    registry.register(Tool("shell.exec",           _shell_exec,          "Run a shell command inside your workspace. Args: cmd=..., timeout=15, background=true",
                           requires_approval=True, supports_background=True))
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

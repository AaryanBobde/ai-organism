"""Publishing habitats — shipping finished work OUT of data/deliverables.

The habitat repo (repo_tools) lets the organism change a codebase; publish
targets let it deliver everything else. The Founder declares destinations in
company.yaml:

    publish_targets:
      - name: docs            # a folder — docs site, shared drive, exports
        kind: folder
        path: C:/sites/docs/aiorg
      - name: team-slack      # a webhook — Slack/Discord/Notion/your API
        kind: webhook
        url: https://hooks.slack.com/services/...
        trusted: true         # standing consent to post without escalation

and agents ship a closed task's frozen deliverables with

    <tool_call>task.publish task=<task_id> target=docs</tool_call>

Safety model: a *folder* target only ever writes inside the configured
``path`` (declaring it in company.yaml is the Founder's consent). A
*webhook* target sends data off-machine, so it is refused unless the target
carries ``trusted: true`` — prompt-injected agents cannot invent new URLs
because the destination set is fixed in config. Every publish is audited
(``deliverable.published``). Only frozen deliverables (the snapshot taken at
task close, already size-capped) can be published — never live workspace
files, so what ships is exactly what was verified.
"""
from __future__ import annotations

import shutil
from pathlib import Path

from ..tasks.artifacts import ArtifactStore, is_textual
from .tools import Tool, ToolContext, ToolResult

_WEBHOOK_TIMEOUT = 30.0


def publish_targets_list(company_cfg) -> list[dict]:
    """Snapshot CompanyConfig.publish_targets into plain dicts for the tools.

    One source of truth for the mapping — used by the Runtime (per-turn
    ToolContext), the CLI's `publish` command and the dashboard.
    """
    out: list[dict] = []
    for t in list(getattr(company_cfg, "publish_targets", None) or []):
        out.append({
            "name": str(getattr(t, "name", "") or ""),
            "kind": str(getattr(t, "kind", "folder") or "folder").lower(),
            "path": str(getattr(t, "path", "") or ""),
            "url": str(getattr(t, "url", "") or ""),
            "token_env": str(getattr(t, "token_env", "") or ""),
            "trusted": bool(getattr(t, "trusted", False)),
            "max_inline_bytes": int(getattr(t, "max_inline_bytes", 100_000) or 0),
        })
    return [t for t in out if t["name"]]


def _targets(ctx: ToolContext) -> list[dict]:
    return list(getattr(ctx, "publish_targets", None) or [])


def _pick_records(store: ArtifactStore, task_id: str,
                  files: list[str]) -> list | str:
    recs = store.list(task_id=task_id)
    if not recs:
        return (f"task {task_id} has no deliverables — close it 'done' with "
                f"artifacts=<files> first; only frozen deliverables publish")
    if files:
        wanted = {f.strip().replace("\\", "/") for f in files if f.strip()}
        recs = [r for r in recs if r.name in wanted]
        missing = wanted - {r.name for r in recs}
        if missing:
            return f"no such deliverable(s) on {task_id}: {', '.join(sorted(missing))}"
    return recs


def _publish_to_folder(store: ArtifactStore, recs: list, target: dict,
                       task_id: str) -> tuple[bool, str]:
    dest_root = Path(target["path"])
    if not target["path"]:
        return (False, f"target {target['name']!r} has no 'path' configured")
    copied = []
    for rec in recs:
        src = store.file_path(rec)  # containment-checked frozen copy
        dest = dest_root / task_id / Path(*rec.name.split("/"))
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        copied.append(rec.name)
    return (True, f"published {len(copied)} file(s) to {dest_root / task_id}: "
                  f"{', '.join(copied[:10])}")


async def _publish_to_webhook(store: ArtifactStore, recs: list, target: dict,
                              *, task_id: str, task_title: str,
                              agent_id: str, transport=None) -> tuple[bool, str]:
    if not target["url"]:
        return (False, f"target {target['name']!r} has no 'url' configured")
    if not target["trusted"]:
        return (False,
                f"webhook target {target['name']!r} is not trusted — the "
                f"Founder must set trusted: true on it in company.yaml "
                f"before work can be posted there")
    try:
        import httpx
    except ImportError:
        return (False, "httpx is not installed; webhook publishing unavailable")
    budget = max(0, int(target.get("max_inline_bytes") or 0))
    files = []
    for rec in recs:
        entry: dict = {"name": rec.name, "size_bytes": rec.size_bytes,
                       "content_type": rec.content_type}
        if is_textual(rec.content_type) and rec.size_bytes <= budget:
            try:
                entry["text"] = store.file_path(rec).read_text(
                    encoding="utf-8", errors="replace")
                budget -= rec.size_bytes
            except OSError:
                pass
        files.append(entry)
    payload = {
        "source": "ai-organism",
        "task_id": task_id,
        "task_title": task_title,
        "agent_id": agent_id,
        "text": f"AI Organism shipped {len(files)} deliverable(s) for task "
                f"{task_id}: {task_title}",
        "files": files,
    }
    import os
    headers = {"Content-Type": "application/json"}
    env = (target.get("token_env") or "").strip()
    token = os.environ.get(env, "") if env else ""
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient(transport=transport,
                                 timeout=_WEBHOOK_TIMEOUT) as client:
        try:
            resp = await client.post(target["url"], json=payload,
                                     headers=headers)
        except httpx.HTTPError as e:
            return (False, f"webhook error: {type(e).__name__}: {e}")
    if resp.status_code >= 300:
        body = (resp.text or "")[:200]
        if token:
            body = body.replace(token, "***")
        return (False, f"webhook {target['name']!r} returned "
                       f"HTTP {resp.status_code}: {body}")
    return (True, f"posted {len(files)} deliverable(s) of task {task_id} "
                  f"to {target['name']!r}")


async def _task_publish(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    targets = _targets(ctx)
    if not targets:
        return ToolResult(False,
                          "no publish targets configured — the Founder adds "
                          "publish_targets: to company.yaml (folder or webhook)")
    task_id = (args.get("task") or args.get("id") or args.get("_pos") or "").strip()
    if not task_id:
        return ToolResult(False, "missing 'task' (the task whose deliverables to publish)")
    name = (args.get("target") or "").strip()
    if not name:
        avail = ", ".join(f"{t['name']} ({t['kind']})" for t in targets)
        return ToolResult(False, f"missing 'target' — configured: {avail}")
    target = next((t for t in targets if t["name"] == name), None)
    if target is None:
        avail = ", ".join(t["name"] for t in targets)
        return ToolResult(False, f"no such target {name!r} — configured: {avail}")

    task = ctx.tasks.get(task_id) if getattr(ctx, "tasks", None) else None
    if task is None:
        return ToolResult(False, f"no such task: {task_id}")
    if task.status != "done":
        return ToolResult(False,
                          f"task {task_id} is {task.status!r} — only work that "
                          f"closed 'done' can be published")

    store = ArtifactStore(ctx.paths.db_path, ctx.paths.deliverables_dir)
    files = [f for f in (args.get("files") or "").split(",") if f.strip()]
    recs = _pick_records(store, task_id, files)
    if isinstance(recs, str):
        return ToolResult(False, recs)

    from ..config import is_hosted
    if target["kind"] == "folder" and is_hosted(ctx.paths.root):
        return ToolResult(False, "a hosted company cannot publish to folders on the "
                                 "host; use a webhook or download the files")
    if target["kind"] == "folder":
        ok, msg = _publish_to_folder(store, recs, target, task_id)
    elif target["kind"] == "webhook":
        ok, msg = await _publish_to_webhook(
            store, recs, target, task_id=task_id, task_title=task.title,
            agent_id=ctx.agent_id,
            transport=getattr(ctx, "publish_transport", None))
    else:
        return ToolResult(False, f"unknown target kind {target['kind']!r} "
                                 f"(folder | webhook)")
    if not ok:
        return ToolResult(False, msg)
    try:
        from ..db import connect
        from ..util import write_audit
        with connect(ctx.paths.db_path) as c:
            write_audit(c, event="deliverable.published", actor_id=ctx.agent_id,
                        payload={"task_id": task_id, "target": target["name"],
                                 "kind": target["kind"],
                                 "files": [r.name for r in recs][:20]})
    except Exception:  # noqa: BLE001 - audit is best-effort here
        pass
    return ToolResult(True, msg)


def register_publish_tools(registry) -> None:
    registry.register(Tool(
        "task.publish", _task_publish,
        "Ship a done task's frozen deliverables to a configured publish "
        "target. Args: task=<task_id>, target=<name>, files=<comma-sep?>"))

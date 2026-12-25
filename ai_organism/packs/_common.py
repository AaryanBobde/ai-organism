"""Helpers shared by built-in pack tools.

Pack tools resolve filesystem paths through `pack_path` so they share the
same sandbox guarantees as `fs.*` / `shell.exec`.
"""
from __future__ import annotations

import json
from pathlib import Path

from ..agent.sandbox import SandboxError, check_writable_name, resolve_in_workspace
from ..agent.tools import ToolContext, ToolResult


def workspace(ctx: ToolContext) -> Path | None:
    if not getattr(ctx, "paths", None):
        return None
    return ctx.paths.workspace_dir(ctx.agent_id)


def pack_path(ctx: ToolContext, rel: str) -> tuple[Path | None, ToolResult | None]:
    """Resolve `rel` inside the agent's workspace.

    Returns `(path, None)` on success; `(None, error_result)` on sandbox
    or workspace failure so callers can `if err: return err`.
    """
    ws = workspace(ctx)
    if ws is None:
        return None, ToolResult(False, "no workspace available")
    try:
        check_writable_name(rel)
        return resolve_in_workspace(ws, rel), None
    except SandboxError as e:
        return None, ToolResult(False, f"sandbox: {e}")


def append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out

"""Per-agent workspace sandboxing for `fs.*` and `shell.exec` tools.

Core invariant: a tool that touches the filesystem MUST resolve through
`resolve_in_workspace`, which guarantees the result is contained inside
`<paths>/data/agents/<agent_id>/workspace/`. Any attempt to escape via
`..`, an absolute path, or a symlink target outside the root raises
`SandboxError`.
"""
from __future__ import annotations

import os
from pathlib import Path


class SandboxError(ValueError):
    """Raised when a path would escape the agent's workspace."""


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def check_writable_name(rel: str) -> None:
    """Refuse to write git's own files.

    Settings in ``.git/config`` or ``~/.gitconfig`` name programs that git
    starts, so an agent that may write files but not run code could still run
    any command on the next ``repo.status``. The repo tools manage these files.
    """
    for part in Path(rel.replace("\\", "/")).parts:
        # Windows treats ".git ", ".git." and the short name as ".git".
        name = part.split(":")[0].rstrip(". ").lower()
        if name in (".git", "git~1", ".gitconfig"):
            raise SandboxError(f"{rel!r}: git's own files cannot be written directly; "
                               "use the repo.* tools")


def resolve_in_workspace(workspace: Path, rel: str) -> Path:
    """Resolve `rel` (which may contain `/`, `..`, or be absolute) under
    `workspace`. Raise `SandboxError` if the resolved path escapes.

    `workspace` itself must be already-resolved (see `Paths.workspace_dir`).
    The resolved target's parent chain is forced to live inside `workspace`,
    so symlinks pointing outside the sandbox are rejected even before any
    write/read happens.
    """
    if not rel or rel.strip() == "":
        return workspace
    raw = rel.strip()
    p = Path(raw)
    if p.is_absolute():
        raise SandboxError(f"absolute paths are not allowed inside the workspace: {raw!r}")
    candidate = (workspace / p)
    # We want a containment check that is robust to non-existent leaf paths
    # (write to new file) AND to existing symlinks. Resolve the *deepest
    # existing ancestor* and require it to live inside the workspace, then
    # combine with the unresolved tail.
    cur = candidate
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    try:
        resolved_anchor = cur.resolve()
    except OSError as e:
        raise SandboxError(f"could not resolve path: {e}") from e
    if not _is_within(resolved_anchor, workspace):
        raise SandboxError(
            f"path {raw!r} escapes the workspace ({resolved_anchor} not under {workspace})"
        )
    # Re-attach the (possibly non-existent) suffix relative to the anchor.
    try:
        suffix = candidate.relative_to(cur)
    except ValueError:
        suffix = Path("")
    final = (resolved_anchor / suffix)
    # Final containment: normalize without requiring existence.
    final_norm = Path(os.path.normpath(str(final)))
    if not _is_within(final_norm, workspace):
        raise SandboxError(
            f"path {raw!r} escapes the workspace (normalized {final_norm} not under {workspace})"
        )
    return final_norm

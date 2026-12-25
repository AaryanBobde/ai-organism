"""The habitat — a real git repository the organism lives in and works on.

Point the company at a repo (``habitat.remote`` in company.yaml) and agents
gain a real software-engineering loop:

    repo.sync → repo.branch → edit via fs.* → verify → repo.commit
        → repo.push (Founder-approved) → pr.open (Founder-approved)
        → pr.status (CI checks) → pr.merge (checks-gated, opt-in)

* Each agent keeps **its own clone** inside its sandboxed workspace — the
  same isolation `fs.*` and the task verifier already run in — so agents
  edit repo files with the tools they already have and `verify_cmd` can run
  the repo's real test suite.
* **Outward actions are gated.** `repo.push` and `pr.open` carry
  ``requires_approval=True``: with HITL on (the default) the Founder
  approves each push/PR, exactly like `shell.exec` and `federation.send`.
  Pushes are further constrained to the configured ``branch_prefix`` and
  never force; the default branch cannot be pushed.
* **Issues are food.** `habitat.issues` lists the repo's open issues
  (wrapped in the same `<untrusted>` envelope as web content — issue text
  is written by strangers) so the org can turn real demand into tasks.
* The GitHub token comes from the company's own database when one was saved
  there (dashboard → Settings → GitHub habitat; keyring-backed, per-company —
  the right shape for multi-tenant hosts), else from the ``habitat.token_env``
  environment variable. Either way it is spliced into the push URL in-memory
  only and redacted from any output or audit. ``habitat.remote`` may also be
  a local path — the whole git loop then works offline (that's how the tests
  run, against a local bare repo).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import urllib.parse
from pathlib import Path

from .tools import Tool, ToolContext, ToolResult
from .web_tools import _defang, _envelope

_GIT_OUTPUT_TAIL = 8_000
_DEFAULT_TIMEOUT = 120.0
_API_TIMEOUT = 30.0


def _cfg(ctx: ToolContext) -> dict:
    return dict(getattr(ctx, "habitat_config", None) or {})


GITHUB_TOKEN_PROVIDER = "github"  # row key in the per-provider secret store


def habitat_config_dict(company_cfg, db_path=None) -> dict:
    """Snapshot CompanyConfig.habitat into the plain dict the tools read.

    One source of truth for the mapping — used by the Runtime (per-turn
    ToolContext) and the CLI's `habitat` commands. When ``db_path`` is given,
    a token saved in that company's own database (Settings → GitHub habitat)
    is resolved into ``token`` and beats ``token_env`` — each company brings
    its own credentials, which is what multi-tenant hosting needs.
    """
    hab = getattr(company_cfg, "habitat", None)
    if hab is None:
        return {"enabled": False}
    token = ""
    if db_path is not None:
        try:
            from ..llm.settings import load_provider_key
            token = load_provider_key(db_path, GITHUB_TOKEN_PROVIDER)
        except Exception:  # noqa: BLE001 — fall back to token_env
            token = ""
    from ..config import is_hosted
    return {
        "hosted": db_path is not None and is_hosted(Path(db_path).parent.parent),
        "token": token,
        "enabled": bool(getattr(hab, "enabled", False)),
        "remote": str(getattr(hab, "remote", "") or ""),
        "default_branch": str(getattr(hab, "default_branch", "main") or "main"),
        "branch_prefix": str(getattr(hab, "branch_prefix", "aiorg/") or "aiorg/"),
        "github_repo": str(getattr(hab, "github_repo", "") or ""),
        "token_env": str(getattr(hab, "token_env", "GITHUB_TOKEN") or ""),
        "api_base": str(getattr(hab, "api_base", "https://api.github.com") or ""),
        "git_timeout": float(getattr(hab, "git_timeout_seconds", 120.0) or 120.0),
        "clone_depth": int(getattr(hab, "clone_depth", 0) or 0),
        "diff_max_bytes": int(getattr(hab, "diff_max_bytes", 60_000) or 60_000),
        "allow_push": bool(getattr(hab, "allow_push", True)),
        "allow_merge": bool(getattr(hab, "allow_merge", False)),
        "merge_method": str(getattr(hab, "merge_method", "squash") or "squash"),
        "merge_require_checks": bool(getattr(hab, "merge_require_checks", True)),
        "max_fix_attempts": int(getattr(hab, "max_fix_attempts", 2) or 0),
    }


def _enabled(cfg: dict) -> str | None:
    """Refusal reason, or None when the habitat is usable."""
    if not cfg.get("enabled", False):
        return "no habitat configured (set habitat.enabled + habitat.remote in company.yaml)"
    if not (cfg.get("remote") or "").strip():
        return "habitat.remote is empty — point it at a git URL or local path"
    if cfg.get("hosted") and not cfg["remote"].strip().startswith("https://"):
        return "a hosted company can only use a repository with an https:// address"
    return None


def repo_name_from_remote(remote: str) -> str:
    """`https://github.com/o/widget.git` / `C:\\src\\widget` → `widget`."""
    tail = remote.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if tail.endswith(".git"):
        tail = tail[:-4]
    tail = re.sub(r"[^A-Za-z0-9._-]+", "-", tail).strip("-.")
    return tail or "habitat"


def _repo_dir(ctx: ToolContext, cfg: dict) -> Path:
    ws = ctx.paths.workspace_dir(ctx.agent_id)
    return ws / repo_name_from_remote(cfg.get("remote") or "")


def _token(cfg: dict) -> str:
    stored = (cfg.get("token") or "").strip()
    if stored:
        return stored
    if cfg.get("hosted"):
        return ""  # GITHUB_TOKEN here is the host's; a visitor chose the address
    env = (cfg.get("token_env") or "").strip()
    return os.environ.get(env, "") if env else ""


def _redact(text: str, token: str) -> str:
    return text.replace(token, "***") if token else text


def _git_env(cwd: Path) -> dict[str, str]:
    """Non-interactive git env, built on the sandbox whitelist.

    HOME must not point INSIDE a working copy: Git Credential Manager (the
    .NET helper bundled with Git for Windows) writes a
    ``system-commandline-sentinel-files/`` directory into HOME on every run,
    and with HOME = the repo dir that junk sat in the clone one
    ``git add -A`` away from shipping in a PR.
    """
    from .builtin_tools import _shell_env
    home = cwd.parent if (cwd / ".git").exists() else cwd
    env = _shell_env(home)
    # The agent can write files in HOME, so git must not read its settings there.
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["XDG_CONFIG_HOME"] = os.devnull
    env["GIT_TERMINAL_PROMPT"] = "0"  # never hang waiting for credentials
    env["GIT_ASKPASS"] = "echo"       # auth failures fail fast instead
    env["GCM_INTERACTIVE"] = "Never"
    return env


async def run_git(
    argv: list[str],
    *,
    cwd: Path,
    timeout: float = _DEFAULT_TIMEOUT,
    token: str = "",
) -> tuple[bool, str]:
    """Run one git command (argv-only, no shell). Returns (ok, output)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            # Two settings that make git start programs; these win over any file.
            "git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
            *argv, cwd=str(cwd), env=_git_env(cwd),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except (OSError, NotImplementedError, FileNotFoundError) as e:
        return (False, f"could not run git: {e} (is git installed and on PATH?)")
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        return (False, f"git {argv[0]} timed out after {timeout:.0f}s")
    out = (stdout or b"").decode("utf-8", errors="replace")
    err = (stderr or b"").decode("utf-8", errors="replace")
    body = out
    if err.strip():
        body = f"{out}\n{err}" if out.strip() else err
    return (proc.returncode == 0,
            _redact(body.strip()[-_GIT_OUTPUT_TAIL:], token))


def _authed_remote(remote: str, token: str) -> str:
    """Splice the token into an https remote for one push (in-memory only)."""
    if not token or not remote.startswith("https://"):
        return remote
    p = urllib.parse.urlsplit(remote)
    if "@" in p.netloc:  # remote already carries credentials — leave it
        return remote
    return urllib.parse.urlunsplit(
        (p.scheme, f"x-access-token:{token}@{p.netloc}", p.path, p.query, p.fragment))


async def _current_branch(repo: Path, timeout: float) -> str:
    ok, out = await run_git(["rev-parse", "--abbrev-ref", "HEAD"],
                            cwd=repo, timeout=timeout)
    return out.strip() if ok else ""


def _ready(ctx: ToolContext, cfg: dict) -> tuple[Path, None] | tuple[None, ToolResult]:
    """Common preamble: habitat enabled + this agent has a clone."""
    reason = _enabled(cfg)
    if reason:
        return (None, ToolResult(False, reason))
    repo = _repo_dir(ctx, cfg)
    if not (repo / ".git").exists():
        return (None, ToolResult(
            False, f"no working copy yet — run <tool_call>repo.sync</tool_call> first"))
    return (repo, None)


# ---------------------------------------------------------------------------
# Git tools
# ---------------------------------------------------------------------------


def _exclude_tool_junk(repo: Path) -> None:
    """Locally ignore files our own tooling drops into working copies.

    Belt to the HOME-redirect braces in ``_git_env``: even if a helper still
    writes junk inside the clone, it must never reach a commit. Uses
    ``.git/info/exclude`` (local-only) so agents can't accidentally commit
    the ignore rules themselves.
    """
    try:
        exclude = repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        wanted = "system-commandline-sentinel-files/"
        if wanted not in existing:
            exclude.write_text(
                existing.rstrip("\n") + ("\n" if existing else "")
                + "# ai-organism: junk written by git credential helpers\n"
                + wanted + "\n",
                encoding="utf-8",
            )
    except OSError:
        pass  # ignore-rule is best-effort; never fail the sync over it


async def _heal_gutted_worktree(repo: Path, timeout: float) -> str:
    """Restore a working tree that lost most of its tracked files.

    A clone or checkout killed mid-flight (timeout, crash) leaves ``.git``
    intact but the files missing — and because sync only fetches once
    ``.git`` exists, every later sync happily reported "up to date" on a
    husk. Agents saw "the repo only contains .git and .editorconfig" and
    escalated in circles. When nearly every tracked file shows as an
    unstaged deletion, that's damage, not intent — check the files out
    again (untracked work is never touched).
    """
    ok, out = await run_git(["status", "--porcelain=v1"], cwd=repo,
                            timeout=timeout)
    if not ok:
        return ""
    lines = [ln for ln in out.splitlines() if ln.strip()]
    gone = [ln for ln in lines if ln.startswith(" D")]
    if len(gone) < 10 or len(gone) < 0.8 * len(lines):
        return ""
    ok, _ = await run_git(["checkout", "--", "."], cwd=repo, timeout=timeout)
    if not ok:
        return ""
    return (f" Restored {len(gone)}+ files that were missing from the "
            f"working tree (an earlier clone/checkout was interrupted).")


async def _repo_sync(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    cfg = _cfg(ctx)
    reason = _enabled(cfg)
    if reason:
        return ToolResult(False, reason)
    timeout = float(cfg.get("git_timeout", _DEFAULT_TIMEOUT))
    remote = (cfg.get("remote") or "").strip()
    repo = _repo_dir(ctx, cfg)
    if (repo / ".git").exists():
        _exclude_tool_junk(repo)  # heal clones made before the ignore rule
        ok, out = await run_git(["fetch", "origin", "--prune"],
                                cwd=repo, timeout=timeout)
        if not ok:
            return ToolResult(False, f"fetch failed:\n{out}")
        healed = await _heal_gutted_worktree(repo, timeout)
        branch = await _current_branch(repo, timeout)
        return ToolResult(True,
                          f"habitat up to date at {repo.name}/ (branch {branch}). "
                          f"{out or 'nothing new fetched'}{healed}".strip())
    argv = ["clone"]
    depth = int(cfg.get("clone_depth", 0) or 0)
    if depth > 0:
        argv += ["--depth", str(depth)]
    argv += [remote, str(repo)]
    existed_before = repo.exists()
    ok, out = await run_git(argv, cwd=ctx.paths.workspace_dir(ctx.agent_id),
                            timeout=timeout, token=_token(cfg))
    if not ok:
        # Never leave a half-written clone behind: with .git present but the
        # checkout incomplete, every later sync would fetch and claim
        # "up to date" on a gutted tree. Only remove what THIS attempt
        # created — a pre-existing directory is not ours to delete.
        if not existed_before and repo.exists():
            import shutil
            shutil.rmtree(repo, ignore_errors=True)
        return ToolResult(False, f"clone failed:\n{out}")
    _exclude_tool_junk(repo)
    return ToolResult(True,
                      f"cloned habitat into your workspace at {repo.name}/ — "
                      f"edit files with fs.* under that folder. {out}".strip())


async def _repo_status(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    cfg = _cfg(ctx)
    repo, fail = _ready(ctx, cfg)
    if fail:
        return fail
    timeout = float(cfg.get("git_timeout", _DEFAULT_TIMEOUT))
    ok, out = await run_git(["status", "--porcelain=v1", "--branch"],
                            cwd=repo, timeout=timeout)
    if not ok:
        return ToolResult(False, out)
    return ToolResult(True, out or "(clean)")


async def _repo_branch(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    cfg = _cfg(ctx)
    repo, fail = _ready(ctx, cfg)
    if fail:
        return fail
    name = (args.get("name") or args.get("_pos") or "").strip()
    if not name:
        return ToolResult(False, "missing 'name' (e.g. name=fix-login-crash)")
    prefix = cfg.get("branch_prefix") or "aiorg/"
    if not name.startswith(prefix):
        name = prefix + name
    if re.search(r"[^A-Za-z0-9/._-]", name):
        return ToolResult(False, "branch names may only use letters, digits, / . _ -")
    timeout = float(cfg.get("git_timeout", _DEFAULT_TIMEOUT))
    ok, out = await run_git(["switch", name], cwd=repo, timeout=timeout)
    if not ok:
        ok, out = await run_git(["switch", "-c", name], cwd=repo, timeout=timeout)
        if not ok:
            return ToolResult(False, f"could not create branch {name}:\n{out}")
    return ToolResult(True, f"on branch {name}")


async def _repo_diff(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    cfg = _cfg(ctx)
    repo, fail = _ready(ctx, cfg)
    if fail:
        return fail
    timeout = float(cfg.get("git_timeout", _DEFAULT_TIMEOUT))
    ref = (args.get("ref") or "HEAD").strip()
    if ref.startswith("-"):
        return ToolResult(False, "ref must be a revision, not an option")
    ok, out = await run_git(["diff", "--stat", "--patch", ref],
                            cwd=repo, timeout=timeout)
    if not ok:
        return ToolResult(False, out)
    cap = int(cfg.get("diff_max_bytes", 60_000))
    if len(out) > cap:
        out = out[:cap] + f"\n[diff truncated at {cap} bytes]"
    return ToolResult(True, _defang(out) or "(no changes)")


async def _repo_log(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    cfg = _cfg(ctx)
    repo, fail = _ready(ctx, cfg)
    if fail:
        return fail
    try:
        n = max(1, min(50, int(args.get("n") or 10)))
    except (TypeError, ValueError):
        n = 10
    timeout = float(cfg.get("git_timeout", _DEFAULT_TIMEOUT))
    ok, out = await run_git(
        ["log", f"-{n}", "--pretty=format:%h %an — %s", "--no-decorate"],
        cwd=repo, timeout=timeout)
    if not ok:
        return ToolResult(False, out)
    # Upstream commit messages are third-party text — defang them.
    return ToolResult(True, _defang(out) or "(no commits)")


async def _repo_commit(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    cfg = _cfg(ctx)
    if _enabled(cfg):
        # No habitat configured → keep the software pack's offline commit
        # journal working exactly as before (same tool name, same args).
        from ..packs.software import _repo_commit as _sim_commit
        return await _sim_commit(ctx, args)
    repo, fail = _ready(ctx, cfg)
    if fail:
        return fail
    message = (args.get("message") or args.get("msg")
               or args.get("_pos") or "").strip()
    if not message:
        return ToolResult(False, "missing 'message'")
    timeout = float(cfg.get("git_timeout", _DEFAULT_TIMEOUT))
    branch = await _current_branch(repo, timeout)
    prefix = cfg.get("branch_prefix") or "aiorg/"
    if not branch.startswith(prefix):
        return ToolResult(
            False, f"you are on {branch!r} — commit only on a work branch "
                   f"(repo.branch name=... creates one under {prefix!r})")
    paths = [p.strip() for p in (args.get("paths") or "").split(",") if p.strip()]
    add_argv = ["add", "--"] + paths if paths else ["add", "-A"]
    ok, out = await run_git(add_argv, cwd=repo, timeout=timeout)
    if not ok:
        return ToolResult(False, f"git add failed:\n{out}")
    ok, out = await run_git(
        ["-c", f"user.name={ctx.agent_id} (AI Organism)",
         "-c", f"user.email={ctx.agent_id}@ai-organism.local",
         "commit", "-m", message[:400]],
        cwd=repo, timeout=timeout)
    if not ok:
        return ToolResult(False, f"commit failed:\n{out}")
    return ToolResult(True, f"committed on {branch}: {out}")


async def _repo_push(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    cfg = _cfg(ctx)
    repo, fail = _ready(ctx, cfg)
    if fail:
        return fail
    if not cfg.get("allow_push", True):
        return ToolResult(False, "pushing is disabled (habitat.allow_push=false)")
    timeout = float(cfg.get("git_timeout", _DEFAULT_TIMEOUT))
    branch = await _current_branch(repo, timeout)
    prefix = cfg.get("branch_prefix") or "aiorg/"
    default_branch = cfg.get("default_branch") or "main"
    if not branch or branch == default_branch or not branch.startswith(prefix):
        return ToolResult(
            False, f"refusing to push {branch!r} — only work branches under "
                   f"{prefix!r} may be pushed, never {default_branch!r}")
    token = _token(cfg)
    push_url = _authed_remote((cfg.get("remote") or "").strip(), token)
    ok, out = await run_git(["push", push_url, f"HEAD:{branch}"],
                            cwd=repo, timeout=timeout, token=token)
    if not ok:
        return ToolResult(False, f"push failed:\n{out}")
    try:
        from ..db import connect
        from ..util import write_audit
        with connect(ctx.paths.db_path) as c:
            write_audit(c, event="habitat.pushed", actor_id=ctx.agent_id,
                        payload={"branch": branch})
    except Exception:  # noqa: BLE001 - audit is best-effort here
        pass
    return ToolResult(True, f"pushed {branch} to origin. {out}".strip())


# ---------------------------------------------------------------------------
# GitHub API (PRs + issues)
# ---------------------------------------------------------------------------


def _api_ready(cfg: dict) -> str | None:
    reason = _enabled(cfg)
    if reason:
        return reason
    if not (cfg.get("github_repo") or "").strip():
        return ("habitat.github_repo is not set (owner/repo) — the git loop "
                "works, but PRs and issues need the GitHub API")
    return None


def _api_headers(cfg: dict) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "ai-organism-habitat/1.0",
    }
    token = _token(cfg)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


async def _pr_open(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    cfg = _cfg(ctx)
    reason = _api_ready(cfg)
    if reason:
        return ToolResult(False, reason)
    repo, fail = _ready(ctx, cfg)
    if fail:
        return fail
    title = (args.get("title") or "").strip()
    if not title:
        return ToolResult(False, "missing 'title'")
    body = (args.get("body") or "").strip()
    timeout = float(cfg.get("git_timeout", _DEFAULT_TIMEOUT))
    branch = (args.get("branch") or "").strip() or await _current_branch(repo, timeout)
    prefix = cfg.get("branch_prefix") or "aiorg/"
    if not branch.startswith(prefix):
        return ToolResult(False, f"PRs may only come from {prefix!r} work branches "
                                 f"(current: {branch!r})")
    try:
        import httpx
    except ImportError:
        return ToolResult(False, "httpx is not installed; GitHub API unavailable")
    gh_repo = cfg["github_repo"].strip()
    api = (cfg.get("api_base") or "https://api.github.com").rstrip("/")
    payload = {
        "title": title[:250],
        "head": branch,
        "base": cfg.get("default_branch") or "main",
        "body": body[:4000] + "\n\n---\nOpened by an AI Organism agent "
                              f"({ctx.agent_id}).",
    }
    transport = getattr(ctx, "habitat_transport", None)
    async with httpx.AsyncClient(transport=transport, timeout=_API_TIMEOUT) as client:
        try:
            resp = await client.post(f"{api}/repos/{gh_repo}/pulls",
                                     json=payload, headers=_api_headers(cfg))
        except httpx.HTTPError as e:
            return ToolResult(False, f"GitHub API error: {type(e).__name__}: {e}")
    if resp.status_code not in (200, 201):
        detail = ""
        try:
            detail = str((resp.json() or {}).get("message") or "")
        except Exception:  # noqa: BLE001
            detail = resp.text[:300]
        return ToolResult(False,
                          f"GitHub refused the PR (HTTP {resp.status_code}): "
                          f"{_redact(detail, _token(cfg))}")
    url = str((resp.json() or {}).get("html_url") or "")
    task_note = ""
    tid = (args.get("task") or "").strip()
    if tid and url and getattr(ctx, "tasks", None):
        try:
            ctx.tasks.set_evidence(tid, evidence_uri=url)
            task_note = f" (recorded as evidence on task {tid})"
        except Exception as e:  # noqa: BLE001
            task_note = f" (could not attach to task {tid}: {e})"
    try:
        from ..db import connect
        from ..util import write_audit
        with connect(ctx.paths.db_path) as c:
            write_audit(c, event="habitat.pr.opened", actor_id=ctx.agent_id,
                        payload={"repo": gh_repo, "branch": branch, "url": url,
                                 "task": tid or None})
    except Exception:  # noqa: BLE001
        pass
    return ToolResult(True, f"pull request opened: {url}{task_note}")


async def fetch_issues(cfg: dict, *, n: int = 10,
                       transport=None) -> list[dict] | str:
    """Open issues (not PRs) as structured dicts, or an error string.

    Each dict: {number, title, body, labels, url}. Shared by the
    `habitat.issues` tool and `ai-organism habitat issues --as-tasks`.
    """
    reason = _api_ready(cfg)
    if reason:
        return reason
    try:
        import httpx
    except ImportError:
        return "httpx is not installed; GitHub API unavailable"
    gh_repo = cfg["github_repo"].strip()
    api = (cfg.get("api_base") or "https://api.github.com").rstrip("/")
    async with httpx.AsyncClient(transport=transport, timeout=_API_TIMEOUT) as client:
        try:
            resp = await client.get(
                f"{api}/repos/{gh_repo}/issues",
                params={"state": "open", "per_page": max(1, min(50, n)),
                        "sort": "created"},
                headers=_api_headers(cfg))
        except httpx.HTTPError as e:
            return f"GitHub API error: {type(e).__name__}: {e}"
    if resp.status_code != 200:
        return f"GitHub API returned HTTP {resp.status_code}"
    try:
        items = resp.json() or []
    except json.JSONDecodeError:
        return "GitHub API returned unparseable JSON"
    out: list[dict] = []
    for it in items:
        if not isinstance(it, dict) or "pull_request" in it:
            continue  # the issues endpoint also returns PRs — skip them
        out.append({
            "number": it.get("number"),
            "title": str(it.get("title") or "").strip(),
            "body": " ".join(str(it.get("body") or "").split()),
            "labels": [str(l.get("name")) for l in (it.get("labels") or [])
                       if isinstance(l, dict)],
            "url": str(it.get("html_url") or ""),
        })
    return out


async def _habitat_issues(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    cfg = _cfg(ctx)
    try:
        n = max(1, min(20, int(args.get("n") or 10)))
    except (TypeError, ValueError):
        n = 10
    issues = await fetch_issues(cfg, n=n,
                                transport=getattr(ctx, "habitat_transport", None))
    if isinstance(issues, str):
        return ToolResult(False, issues)
    gh_repo = cfg.get("github_repo", "")
    if not issues:
        return ToolResult(True, f"(no open issues on {gh_repo})")
    lines = []
    for it in issues:
        line = f"#{it['number']} {it['title']}"
        if it["labels"]:
            line += f" [{','.join(it['labels'])}]"
        if it["body"]:
            line += f" — {it['body'][:200]}"
        lines.append(line)
    # Issue text is written by strangers on the internet.
    return ToolResult(True, _envelope(f"github-issues:{gh_repo}", "\n".join(lines)))


# ---------------------------------------------------------------------------
# Merge pipeline (PR status + checks-gated merge)
# ---------------------------------------------------------------------------

_MERGE_METHODS = {"merge", "squash", "rebase"}
# Check-run conclusions that do not block a merge.
_CHECK_OK = {"success", "neutral", "skipped"}


async def _api_get(cfg: dict, path: str, *, params: dict | None = None,
                   transport=None):
    """GET a GitHub API path. Returns parsed JSON or an error string."""
    try:
        import httpx
    except ImportError:
        return "httpx is not installed; GitHub API unavailable"
    api = (cfg.get("api_base") or "https://api.github.com").rstrip("/")
    async with httpx.AsyncClient(transport=transport, timeout=_API_TIMEOUT) as client:
        try:
            resp = await client.get(f"{api}{path}", params=params,
                                    headers=_api_headers(cfg))
        except httpx.HTTPError as e:
            return f"GitHub API error: {type(e).__name__}: {e}"
    if resp.status_code != 200:
        return f"GitHub API returned HTTP {resp.status_code} for {path}"
    try:
        return resp.json()
    except json.JSONDecodeError:
        return "GitHub API returned unparseable JSON"


async def fetch_open_prs(cfg: dict, *, n: int = 20,
                         transport=None) -> list[dict] | str:
    """Open PRs as dicts {number, title, head, base, draft, url, sha},
    or an error string. Shared by `pr.status`, the CLI and the dashboard."""
    reason = _api_ready(cfg)
    if reason:
        return reason
    gh_repo = cfg["github_repo"].strip()
    items = await _api_get(
        cfg, f"/repos/{gh_repo}/pulls",
        params={"state": "open", "per_page": max(1, min(50, n))},
        transport=transport)
    if isinstance(items, str):
        return items
    out: list[dict] = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        out.append({
            "number": it.get("number"),
            "title": str(it.get("title") or "").strip(),
            "head": str(((it.get("head") or {}).get("ref")) or ""),
            "base": str(((it.get("base") or {}).get("ref")) or ""),
            "sha": str(((it.get("head") or {}).get("sha")) or ""),
            "draft": bool(it.get("draft")),
            "url": str(it.get("html_url") or ""),
        })
    return out


async def fetch_pr(cfg: dict, number: int, *, transport=None) -> dict | str:
    """One PR (full GitHub payload trimmed to what we use), or an error string."""
    reason = _api_ready(cfg)
    if reason:
        return reason
    gh_repo = cfg["github_repo"].strip()
    it = await _api_get(cfg, f"/repos/{gh_repo}/pulls/{int(number)}",
                        transport=transport)
    if isinstance(it, str):
        return it
    return {
        "number": it.get("number"),
        "title": str(it.get("title") or "").strip(),
        "state": str(it.get("state") or ""),
        "merged": bool(it.get("merged")),
        "draft": bool(it.get("draft")),
        "head": str(((it.get("head") or {}).get("ref")) or ""),
        "base": str(((it.get("base") or {}).get("ref")) or ""),
        "sha": str(((it.get("head") or {}).get("sha")) or ""),
        "mergeable": it.get("mergeable"),
        "url": str(it.get("html_url") or ""),
    }


async def fetch_check_state(cfg: dict, sha: str, *,
                            transport=None) -> dict | str:
    """CI verdict for a commit, combining check-runs and legacy statuses.

    Returns {"state": "success"|"pending"|"failure"|"none", "detail": str}.
    "none" means the repo reported no CI at all for this commit.
    """
    reason = _api_ready(cfg)
    if reason:
        return reason
    gh_repo = cfg["github_repo"].strip()
    runs = await _api_get(cfg, f"/repos/{gh_repo}/commits/{sha}/check-runs",
                          transport=transport)
    if isinstance(runs, str):
        return runs
    combined = await _api_get(cfg, f"/repos/{gh_repo}/commits/{sha}/status",
                              transport=transport)
    if isinstance(combined, str):
        return combined
    check_runs = list((runs or {}).get("check_runs") or [])
    n_statuses = int((combined or {}).get("total_count") or 0)
    parts: list[str] = []
    failed = [str(r.get("name") or "?") for r in check_runs
              if r.get("status") == "completed"
              and str(r.get("conclusion") or "") not in _CHECK_OK]
    running = [str(r.get("name") or "?") for r in check_runs
               if r.get("status") != "completed"]
    passed = len(check_runs) - len(failed) - len(running)
    if check_runs:
        parts.append(f"{passed}/{len(check_runs)} checks passed")
    status_state = str((combined or {}).get("state") or "")
    if n_statuses:
        parts.append(f"commit status: {status_state}")
    detail = "; ".join(parts) if parts else "no CI configured"
    if failed or (n_statuses and status_state in ("failure", "error")):
        if failed:
            detail += f" — failing: {', '.join(failed[:5])}"
        return {"state": "failure", "detail": detail}
    if running or (n_statuses and status_state == "pending"):
        if running:
            detail += f" — running: {', '.join(running[:5])}"
        return {"state": "pending", "detail": detail}
    if check_runs or n_statuses:
        return {"state": "success", "detail": detail}
    return {"state": "none", "detail": detail}


async def merge_pr_api(cfg: dict, number: int, *, method: str,
                       transport=None) -> tuple[bool, str]:
    """PUT the merge. Returns (ok, message). No policy here — callers gate."""
    try:
        import httpx
    except ImportError:
        return (False, "httpx is not installed; GitHub API unavailable")
    gh_repo = cfg["github_repo"].strip()
    api = (cfg.get("api_base") or "https://api.github.com").rstrip("/")
    async with httpx.AsyncClient(transport=transport, timeout=_API_TIMEOUT) as client:
        try:
            resp = await client.put(
                f"{api}/repos/{gh_repo}/pulls/{int(number)}/merge",
                json={"merge_method": method}, headers=_api_headers(cfg))
        except httpx.HTTPError as e:
            return (False, f"GitHub API error: {type(e).__name__}: {e}")
    try:
        body = resp.json() or {}
    except json.JSONDecodeError:
        body = {}
    if resp.status_code == 200 and body.get("merged"):
        return (True, str(body.get("sha") or ""))
    msg = str(body.get("message") or f"HTTP {resp.status_code}")
    return (False, _redact(msg, _token(cfg)))


async def merge_pr_gated(cfg: dict, number: int, *, method: str = "",
                         transport=None) -> tuple[bool, str, dict | None]:
    """The whole merge policy in one place: (ok, message, pr_or_None).

    Guards, in order: habitat.allow_merge is on; the PR is open, not a
    draft, from a ``branch_prefix`` work branch into the default branch;
    and (unless merge_require_checks is off) its CI is green. Used by the
    `pr.merge` tool and `ai-organism habitat prs --merge-green`.
    """
    if not cfg.get("allow_merge", False):
        return (False,
                "merging is disabled — the Founder must set "
                "habitat.allow_merge: true in company.yaml (CI checks then "
                "stand in for human code review)", None)
    pr = await fetch_pr(cfg, number, transport=transport)
    if isinstance(pr, str):
        return (False, pr, None)
    prefix = cfg.get("branch_prefix") or "aiorg/"
    default_branch = cfg.get("default_branch") or "main"
    if pr["merged"] or pr["state"] != "open":
        return (False, f"PR #{number} is not open "
                       f"({'already merged' if pr['merged'] else pr['state']})", pr)
    if pr["draft"]:
        return (False, f"PR #{number} is a draft — mark it ready first", pr)
    if not pr["head"].startswith(prefix):
        return (False, f"PR #{number} head {pr['head']!r} is not a {prefix!r} "
                       f"work branch — only organism branches may be auto-merged", pr)
    if pr["base"] != default_branch:
        return (False, f"PR #{number} targets {pr['base']!r}, "
                       f"not {default_branch!r}", pr)
    checks_note = ""
    if cfg.get("merge_require_checks", True):
        verdict = await fetch_check_state(cfg, pr["sha"], transport=transport)
        if isinstance(verdict, str):
            return (False, verdict, pr)
        if verdict["state"] == "failure":
            return (False, f"refusing to merge PR #{number} — {verdict['detail']}. "
                           f"Fix the branch and push again.", pr)
        if verdict["state"] == "pending":
            return (False, f"PR #{number} checks are still running "
                           f"({verdict['detail']}) — try again later", pr)
        checks_note = f" ({verdict['detail']})"
    method = (method or cfg.get("merge_method") or "squash").strip().lower()
    if method not in _MERGE_METHODS:
        return (False, f"merge method must be one of {sorted(_MERGE_METHODS)}", pr)
    ok, msg = await merge_pr_api(cfg, number, method=method, transport=transport)
    if not ok:
        return (False, f"GitHub refused the merge: {msg}", pr)
    return (True, f"merged PR #{number} into {default_branch} "
                  f"via {method}{checks_note} — {msg[:12]}", pr)


# Caps on what one pr.feedback read may cost: per-item and total. Feedback is
# input for ONE bounded repair attempt, not a transcript to re-read forever.
_FEEDBACK_ITEM_CHARS = 1_200
_FEEDBACK_TOTAL_CHARS = 8_000


async def fetch_pr_feedback(cfg: dict, number: int, *,
                            transport=None) -> dict | str:
    """Everything an agent needs to repair a red PR, in one read.

    Returns {"pr": <fetch_pr dict>, "failing": [{name, summary}],
    "reviews": [{state, body}], "comments": [{path, line, body}]}
    or an error string. Bodies are size-capped at the source — CI logs and
    reviewer prose are repair input, not something to stream in full.
    """
    pr = await fetch_pr(cfg, number, transport=transport)
    if isinstance(pr, str):
        return pr
    gh_repo = cfg["github_repo"].strip()

    def _cap(s) -> str:
        return " ".join(str(s or "").split())[:_FEEDBACK_ITEM_CHARS]

    failing: list[dict] = []
    runs = await _api_get(cfg, f"/repos/{gh_repo}/commits/{pr['sha']}/check-runs",
                          transport=transport)
    if isinstance(runs, dict):
        for r in (runs.get("check_runs") or []):
            if not isinstance(r, dict) or r.get("status") != "completed":
                continue
            if str(r.get("conclusion") or "") in _CHECK_OK:
                continue
            out = r.get("output") or {}
            failing.append({
                "name": _cap(r.get("name") or "?"),
                "summary": _cap(f"{out.get('title') or ''} "
                                f"{out.get('summary') or ''} "
                                f"{out.get('text') or ''}".strip()),
            })
    reviews: list[dict] = []
    got = await _api_get(cfg, f"/repos/{gh_repo}/pulls/{number}/reviews",
                         transport=transport)
    if isinstance(got, list):
        for r in got:
            if not isinstance(r, dict):
                continue
            state = str(r.get("state") or "")
            if state == "APPROVED" or not (r.get("body") or "").strip():
                continue
            reviews.append({"state": state, "body": _cap(r.get("body"))})
    comments: list[dict] = []
    got = await _api_get(cfg, f"/repos/{gh_repo}/pulls/{number}/comments",
                         transport=transport)
    if isinstance(got, list):
        for r in got[:20]:
            if not isinstance(r, dict):
                continue
            comments.append({"path": str(r.get("path") or ""),
                             "line": r.get("line"),
                             "body": _cap(r.get("body"))})
    return {"pr": pr, "failing": failing, "reviews": reviews,
            "comments": comments}


async def _pr_feedback(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    cfg = _cfg(ctx)
    reason = _api_ready(cfg)
    if reason:
        return ToolResult(False, reason)
    raw = (args.get("pr") or args.get("number") or args.get("_pos") or "").strip()
    try:
        number = int(raw.lstrip("#"))
    except ValueError:
        return ToolResult(False, "missing 'pr' (the PR number to read feedback for)")
    fb = await fetch_pr_feedback(
        cfg, number, transport=getattr(ctx, "habitat_transport", None))
    if isinstance(fb, str):
        return ToolResult(False, fb)
    pr = fb["pr"]
    lines = [f"PR #{pr['number']} {pr['title']} "
             f"[{pr['head']} → {pr['base']}] state={pr['state']}"]
    if fb["failing"]:
        lines.append("\nFAILING CHECKS:")
        for f in fb["failing"]:
            lines.append(f"- {f['name']}: {f['summary'] or '(no output)'}")
    if fb["reviews"]:
        lines.append("\nREVIEWS:")
        for r in fb["reviews"]:
            lines.append(f"- [{r['state']}] {r['body']}")
    if fb["comments"]:
        lines.append("\nINLINE COMMENTS:")
        for c in fb["comments"]:
            where = f"{c['path']}:{c['line']}" if c["line"] else c["path"]
            lines.append(f"- {where}: {c['body']}")
    if not (fb["failing"] or fb["reviews"] or fb["comments"]):
        lines.append("\nno failing checks and no review feedback — if checks "
                     "are green this PR may be ready to merge (pr.status).")
    body = "\n".join(lines)[:_FEEDBACK_TOTAL_CHARS]
    # CI logs and reviewer text are third-party content — envelope + defang.
    return ToolResult(True, _envelope(
        f"github-pr-feedback:{cfg.get('github_repo')}#{number}", body)
        + "\nFix on the SAME branch: repo.sync → repo.branch "
          f"name={pr['head'].removeprefix(cfg.get('branch_prefix') or 'aiorg/')} "
          "→ edit → verify locally → repo.commit → repo.push. The PR updates "
          "itself; do NOT open a new PR.")


async def _pr_status(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    cfg = _cfg(ctx)
    transport = getattr(ctx, "habitat_transport", None)
    raw = (args.get("pr") or args.get("number") or args.get("_pos") or "").strip()
    if not raw:
        prs = await fetch_open_prs(cfg, transport=transport)
        if isinstance(prs, str):
            return ToolResult(False, prs)
        if not prs:
            return ToolResult(True, f"(no open PRs on {cfg.get('github_repo')})")
        lines = [f"#{p['number']} {p['title']} [{p['head']} → {p['base']}]"
                 + (" (draft)" if p["draft"] else "") for p in prs]
        # PR titles can be authored by strangers — defang them.
        return ToolResult(True, _defang("\n".join(lines))
                          + "\n\nUse pr.status pr=<n> for checks & mergeability.")
    try:
        number = int(raw.lstrip("#"))
    except ValueError:
        return ToolResult(False, f"'pr' must be a PR number, got {raw!r}")
    pr = await fetch_pr(cfg, number, transport=transport)
    if isinstance(pr, str):
        return ToolResult(False, pr)
    verdict = await fetch_check_state(cfg, pr["sha"], transport=transport)
    checks = verdict["detail"] if isinstance(verdict, dict) else verdict
    state = "merged" if pr["merged"] else pr["state"]
    return ToolResult(True, _defang(
        f"PR #{pr['number']} {pr['title']}\n"
        f"state: {state}{' (draft)' if pr['draft'] else ''} · "
        f"{pr['head']} → {pr['base']}\n"
        f"checks: {checks}\n{pr['url']}"))


async def _pr_merge(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    cfg = _cfg(ctx)
    reason = _api_ready(cfg)
    if reason:
        return ToolResult(False, reason)
    raw = (args.get("pr") or args.get("number") or args.get("_pos") or "").strip()
    try:
        number = int(raw.lstrip("#"))
    except ValueError:
        return ToolResult(False, "missing 'pr' (the PR number to merge)")
    ok, msg, pr = await merge_pr_gated(
        cfg, number, method=(args.get("method") or "").strip(),
        transport=getattr(ctx, "habitat_transport", None))
    if not ok:
        return ToolResult(False, msg)
    try:
        from ..db import connect
        from ..util import write_audit
        with connect(ctx.paths.db_path) as c:
            write_audit(c, event="habitat.pr.merged", actor_id=ctx.agent_id,
                        payload={"repo": cfg.get("github_repo"), "pr": number,
                                 "branch": (pr or {}).get("head"),
                                 "url": (pr or {}).get("url")})
    except Exception:  # noqa: BLE001 - audit is best-effort here
        pass
    return ToolResult(True, msg)


def register_repo_tools(registry) -> None:
    registry.register(Tool(
        "repo.sync", _repo_sync,
        "Clone (or fetch) the company's habitat repository into your workspace."))
    registry.register(Tool(
        "repo.status", _repo_status,
        "Show your habitat working copy's branch + changed files."))
    registry.register(Tool(
        "repo.branch", _repo_branch,
        "Create/switch to a work branch. Args: name=fix-login (prefix added)"))
    registry.register(Tool(
        "repo.diff", _repo_diff,
        "Show your uncommitted changes. Args: ref=HEAD (or origin/main...HEAD)"))
    registry.register(Tool(
        "repo.log", _repo_log,
        "Recent commits in the habitat. Args: n=10"))
    registry.register(Tool(
        "repo.commit", _repo_commit,
        "Commit your changes on the current work branch. Args: message=..., paths=<comma-sep?>"))
    registry.register(Tool(
        "repo.push", _repo_push,
        "Push your work branch to the habitat remote (Founder approves).",
        requires_approval=True))
    registry.register(Tool(
        "pr.open", _pr_open,
        "Open a GitHub pull request from your pushed work branch (Founder approves). "
        "Args: title=..., body=..., branch=<current?>, task=<task_id?> (PR url becomes its evidence)",
        requires_approval=True))
    registry.register(Tool(
        "habitat.issues", _habitat_issues,
        "List the habitat repo's open GitHub issues (read-only). Args: n=10"))
    registry.register(Tool(
        "pr.status", _pr_status,
        "List open PRs, or show one PR's CI checks & mergeability. Args: pr=<number?>"))
    registry.register(Tool(
        "pr.merge", _pr_merge,
        "Merge a green PR into the default branch (needs habitat.allow_merge; "
        "CI checks must pass). Args: pr=<number>, method=merge|squash|rebase"))
    registry.register(Tool(
        "pr.feedback", _pr_feedback,
        "Read a PR's CI failure output and review comments (one capped read) "
        "so you can push fixes to the same branch. Args: pr=<number>"))

"""Software-IT pack — code/repo workflows inside the agent's workspace.

All filesystem touches are sandboxed via the `pack_path` helper. `tests.run`
runs the real tests. `repo.commit` and `pr.draft` are offline stand-ins: they
only write notes, and are replaced by the real git tools once a habitat
repository is connected.

Tools:
  * `repo.snapshot path=.`        — list files (recursively) under a workspace dir.
  * `repo.commit msg=... files=…` — appends a record to `.ai_organism/commits.jsonl`.
  * `pr.draft title=... body=...` — writes `prs/<n>.md` and indexes it.
  * `lint.check path=...`         — flags long-line / TODO offenses for a file.
  * `tests.run path=...`          — runs the tests (pytest, or unittest when
                                    pytest is not installed).
"""
from __future__ import annotations

import json
import re
import shlex

from ..agent.tools import Tool, ToolContext, ToolResult
from ._common import append_jsonl, pack_path, read_jsonl
from . import register_pack
from .core import Pack  # type: ignore  -- re-exported below


async def _repo_snapshot(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    rel = args.get("path") or args.get("_pos") or "."
    target, err = pack_path(ctx, rel if rel != "." else "")
    if err:
        return err
    if target is None or not target.exists():
        return ToolResult(True, "(empty)")
    if target.is_file():
        return ToolResult(True, str(target.relative_to(target.parent)))
    files: list[str] = []
    for p in sorted(target.rglob("*")):
        if p.is_file():
            try:
                files.append(str(p.relative_to(target)))
            except ValueError:
                continue
    if not files:
        return ToolResult(True, "(empty)")
    return ToolResult(True, "\n".join(files))


async def _repo_commit(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    msg = args.get("msg") or args.get("message") or args.get("_pos", "")
    if not msg:
        return ToolResult(False, "missing 'msg'")
    files = [f.strip() for f in (args.get("files") or "").split(",") if f.strip()]
    log, err = pack_path(ctx, ".ai_organism/commits.jsonl")
    if err:
        return err
    record = {"msg": msg, "files": files, "by": ctx.agent_id}
    append_jsonl(log, record)
    return ToolResult(True, f"recorded commit ({len(files)} files): {msg[:80]}")


async def _pr_draft(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    title = args.get("title")
    body = args.get("body") or args.get("_pos", "")
    if not title:
        return ToolResult(False, "need title=..., body=...")
    index_path, err = pack_path(ctx, "prs/_index.json")
    if err:
        return err
    index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else {"next": 1, "items": []}
    pr_id = int(index.get("next", 1))
    pr_path, err = pack_path(ctx, f"prs/{pr_id:04d}.md")
    if err:
        return err
    pr_path.parent.mkdir(parents=True, exist_ok=True)
    pr_path.write_text(f"# PR #{pr_id}: {title}\n\nAuthor: {ctx.agent_id}\n\n{body}\n", encoding="utf-8")
    index["next"] = pr_id + 1
    index["items"].append({"id": pr_id, "title": title, "by": ctx.agent_id})
    index_path.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
    return ToolResult(True, f"drafted PR #{pr_id}: {title} -> prs/{pr_id:04d}.md")


async def _lint_check(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    rel = args.get("path") or args.get("_pos", "")
    if not rel:
        return ToolResult(False, "missing 'path'")
    target, err = pack_path(ctx, rel)
    if err:
        return err
    if target is None or not target.is_file():
        return ToolResult(False, f"not a regular file: {rel}")
    issues: list[str] = []
    try:
        text = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return ToolResult(False, f"file is not utf-8 text: {rel}")
    for i, line in enumerate(text.splitlines(), start=1):
        if len(line) > 100:
            issues.append(f"{rel}:{i}: line too long ({len(line)} > 100)")
        if "TODO" in line or "FIXME" in line:
            issues.append(f"{rel}:{i}: TODO/FIXME left in source")
    if not issues:
        return ToolResult(True, f"lint ok: {rel}")
    return ToolResult(False, "\n".join(issues[:50]))


_PASSED_RE = re.compile(r"\b(\d+) passed\b")
_RAN_RE = re.compile(r"^Ran (\d+) tests?", re.MULTILINE)


async def _tests_run(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    """Run the tests for real.

    This used to count ``test_*.py`` files and answer "ok", which taught agents
    that untested code had passed its tests.
    """
    rel = args.get("path") or args.get("_pos") or "."
    target, err = pack_path(ctx, rel if rel != "." else "")
    if err:
        return err
    if target is None or not target.exists():
        return ToolResult(False, f"no such path: {rel}")
    if not getattr(ctx, "shell_tools_enabled", True):
        return ToolResult(False, "tests were NOT run: this company is not allowed "
                                 "to run code (shell_tools_enabled=false)")
    from ..agent.shell_policy import have_pytest
    from ..tasks.proof import record_run
    from ..tasks.verify import run_verify_cmd
    ws = ctx.paths.workspace_dir(ctx.agent_id)
    # Run where a person would: in the project folder, so its modules import.
    here = target if target.is_dir() else target.parent
    if here != ws and here.name.lower() in ("test", "tests"):
        here = here.parent
    where = target.relative_to(here).as_posix()
    if have_pytest():
        argv = ["python", "-m", "pytest", "-q", "--rootdir=.",
                "-p", "no:cacheprovider", where]
    elif target.is_file():
        argv = ["python", "-m", "unittest", where]
    else:
        argv = ["python", "-m", "unittest", "discover", "-s", where, "-t", "."]
    cmd = shlex.join(argv)
    res = await run_verify_cmd(cmd=cmd, workspace=ws, cwd=here,
                               timeout=float(getattr(ctx, "verify_timeout", 60.0)))
    m = _PASSED_RE.search(res.output) or _RAN_RE.search(res.output)
    count = int(m.group(1)) if m else 0
    if res.ok and count:
        record_run(ctx.paths, ctx.agent_id, cmd, tests=count)
        return ToolResult(True, f"{count} test(s) passed\n{res.output}")
    if res.ok or "no tests ran" in res.output:
        return ToolResult(False, f"no tests found under {rel}. Name test files "
                                 "test_*.py and test functions test_*.")
    return ToolResult(False, f"tests FAILED\n{res.output}")


def _tests_auto_ok(ctx: ToolContext, args: dict[str, str]) -> bool:
    from ..agent.shell_policy import runs_without_approval
    return runs_without_approval("python -m pytest", getattr(ctx, "shell_auto_approve", None))


_ROLES: dict[str, str] = {
    "qa_engineer": """\
role: qa_engineer
rank: 5
system_prompt_template: prompts/base.j2
description: "Owns test coverage, lint discipline, and PR-review feedback loops. Software-IT pack."
authority:
  budget_tokens_per_day: 150000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
  - "fs.*"
  - "shell.exec"
  - "repo.*"
  - "pr.*"
  - "lint.*"
  - "tests.*"
kpis: [outcomes, peer_review, manager_review]
""",
    "release_manager": """\
role: release_manager
rank: 4
system_prompt_template: prompts/base.j2
description: "Owns the release pipeline: cuts versions, drafts PRs, gates merges. Software-IT pack."
authority:
  can_assign_to: ["qa_engineer", "engineer", "intern"]
  can_review: ["qa_engineer"]
  can_propose_promotion: true
  budget_tokens_per_day: 200000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
  - "fs.*"
  - "shell.exec"
  - "repo.*"
  - "pr.*"
  - "tests.*"
kpis: [outcomes, manager_review, reports_growth]
""",
}


def build() -> Pack:
    return Pack(
        name="software",
        description="Software-IT: repo manipulation, PR drafts, lint, tests.",
        roles=_ROLES,
        tools=[
            Tool("repo.snapshot", _repo_snapshot, "List files under a workspace path. Args: path=<rel?>"),
            Tool("repo.commit",   _repo_commit,   "Record a commit log entry. Args: msg=..., files=a.py,b.py"),
            Tool("pr.draft",      _pr_draft,      "Draft a PR. Args: title=..., body=..."),
            Tool("lint.check",    _lint_check,    "Lint a single file. Args: path=<rel>"),
            Tool("tests.run",     _tests_run,     "Run the tests in your workspace and see the output. Args: path=<rel?>",
                 requires_approval=True, auto_approve=_tests_auto_ok),
        ],
    )


register_pack("software", build)

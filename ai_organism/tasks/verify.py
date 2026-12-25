"""Automated task verification — objective outcomes.

A task may carry a ``verify_cmd``, authored by the task *creator* at
``task.create``. When the task is closed 'done', the command runs in the
owner's workspace (argv only — no shell interpretation, whitelisted env,
timeout, program allowlist):

  * exit 0  → verified. The close proceeds and, when the check's author is
    not the doer, an eval_score is recorded under evaluator 'verifier:auto'.
  * exit ≠0 → the close is REFUSED so the owner iterates on the work.

Partial credit: a passing verifier may print a final line
``VERIFY_SCORE: <0..1>`` (e.g. a test-pass ratio) which becomes the score
instead of 1.0.
"""
from __future__ import annotations

import asyncio
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

AUTO_EVALUATOR = "verifier:auto"

_OUTPUT_TAIL = 4_000  # chars of verifier output surfaced to the agent
_SCORE_RE = re.compile(r"^VERIFY_SCORE:\s*([0-9]*\.?[0-9]+)\s*$", re.MULTILINE)


@dataclass
class VerifyResult:
    ok: bool
    score: float
    output: str


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, float(x)))


async def run_verify_cmd(
    *,
    cmd: str,
    workspace: Path,
    timeout: float = 60.0,
    allowed_commands: list[str] | None = None,
    cwd: Path | None = None,
) -> VerifyResult:
    """Run a creator-authored verifier command inside `workspace` (or `cwd`,
    a folder in it)."""
    try:
        argv = shlex.split(cmd, posix=True)
    except ValueError as e:
        return VerifyResult(False, 0.0, f"could not parse verify_cmd: {e}")
    if not argv:
        return VerifyResult(False, 0.0, "empty verify_cmd")
    prog = Path(argv[0]).name.lower()
    if prog.endswith(".exe"):
        prog = prog[:-4]
    if allowed_commands and prog not in {a.lower() for a in allowed_commands}:
        return VerifyResult(
            False, 0.0,
            f"verifier program {prog!r} is not in verify_allowed_commands",
        )

    from ..agent.builtin_tools import _shell_env
    from ..agent.shell_policy import resolve_program
    argv = resolve_program(argv)
    workspace.mkdir(parents=True, exist_ok=True)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(cwd or workspace), env=_shell_env(workspace),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except (OSError, NotImplementedError, FileNotFoundError) as e:
        return VerifyResult(False, 0.0, f"could not spawn verifier: {e}")
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        return VerifyResult(False, 0.0, f"verifier timed out after {timeout:.0f}s")

    out = (stdout or b"").decode("utf-8", errors="replace")
    err = (stderr or b"").decode("utf-8", errors="replace")
    ok = proc.returncode == 0
    score = 1.0 if ok else 0.0
    if ok:
        m = None
        for m in _SCORE_RE.finditer(out):
            pass  # keep the last VERIFY_SCORE line
        if m is not None:
            score = _clamp01(float(m.group(1)))

    body = f"exit={proc.returncode}\n--- stdout ---\n{out[-_OUTPUT_TAIL:]}"
    if err.strip():
        body += f"\n--- stderr ---\n{err[-_OUTPUT_TAIL:]}"
    return VerifyResult(ok, score, body)

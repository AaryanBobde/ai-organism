"""Proof that delivered code was run.

An agent could close a task 'done' with a script that crashed on its first
line, because nothing connected "I finished" to "it ran". Successful runs are
now noted here, outside the agent's workspace so the note cannot be written by
hand, and closing a task that delivers code requires one that is newer than the
code and is about that code.
"""
from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path

RUNNABLE = {".py", ".js", ".mjs", ".cjs"}
_KEEP = 200


def _log_path(paths, agent_id: str) -> Path:
    return paths.agent_dir(agent_id) / "runs.jsonl"


def record_run(paths, agent_id: str, cmd: str, *, tests: int = 0) -> None:
    """Note a run that exited cleanly. ``tests`` is how many tests passed."""
    p = _log_path(paths, agent_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = p.read_text(encoding="utf-8").splitlines()[-_KEEP:] if p.exists() else []
    lines.append(json.dumps({"ts": time.time(), "cmd": cmd, "tests": int(tests)}))
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _runs(paths, agent_id: str) -> list[dict]:
    p = _log_path(paths, agent_id)
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _is_about(cmd: str, names: set[str]) -> bool:
    if re.search(r"py_compile|compileall|(^|\s)(-V|--version)(\s|$)", cmd):
        return False  # does not run the file
    return any(re.search(rf"(?<!\w){re.escape(n)}(?!\w)", cmd) for n in names)


def missing_proof(paths, agent_id: str, files: list[tuple[Path, str]]) -> str:
    """'' when the code in ``files`` has been run since it last changed,
    otherwise what the agent should do about it."""
    code = [(src, name) for src, name in files
            if src.suffix.lower() in RUNNABLE
            and (src.suffix.lower() == ".py" or shutil.which("node"))]
    if not code:
        return ""
    changed = max(src.stat().st_mtime for src, _ in code)
    names = {Path(name).name for _, name in code} | {Path(name).stem for _, name in code}
    for run in reversed(_runs(paths, agent_id)):
        if run.get("ts", 0) < changed:
            continue
        if run.get("tests", 0) > 0 or _is_about(run.get("cmd", ""), names):
            return ""
    listed = ", ".join(name for _, name in code)
    return (f"task not closed: {listed} changed after the last successful run, or "
            "was never run. Run the tests with tests.run (or run the program with "
            "shell.exec), fix whatever fails, then close the task again."
            + (" For JavaScript that only runs in a browser, `node --check <file>` is enough."
               if any(src.suffix.lower() != ".py" for src, _ in code) else ""))

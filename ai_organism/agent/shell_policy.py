"""Which commands agents may run without asking the Founder each time.

Every ``shell.exec`` used to wait for approval, so an engineer could not run its
own tests. The gate was not protecting much either: ``verify_cmd`` on a task
already ran agent-written Python and Node unattended. ``shell.exec``,
``tests.run`` and the ``verify_cmd`` an agent writes now share this rule.

This is a convenience policy, not a sandbox. A Python script can do anything
your user account can. Run the company in a container or a separate account if
that matters, set ``shell_auto_approve: []`` to approve every command, or set
``shell_tools_enabled: false`` to stop agents running anything at all.
"""
from __future__ import annotations

import importlib.util
import shlex
import shutil
import sys

DEFAULT_AUTO_APPROVE = ["python", "python3", "pytest", "node"]

# Modules that fetch and install code from the internet: always ask.
_ASK_MODULES = {"pip", "ensurepip", "easy_install"}


def _program(argv0: str) -> str:
    name = argv0.lower()
    return name[:-4] if name.endswith(".exe") else name


def runs_without_approval(cmd: str, allowed: list[str] | None,
                          *, allow_shell: bool = False) -> bool:
    if allow_shell or not allowed:
        return False
    try:
        argv = shlex.split(cmd or "", posix=True)
    except ValueError:
        return False
    # A path such as ./python could be any program, so only bare names count.
    if not argv or "/" in argv[0] or "\\" in argv[0]:
        return False
    prog = _program(argv[0])
    if prog not in {a.lower() for a in allowed}:
        return False
    if prog in ("python", "python3"):
        return _python_module(argv[1:]) not in _ASK_MODULES
    return True


# Interpreter options that take their value from the next word.
_WITH_VALUE = {"-W", "-X", "--check-hash-based-pycs"}


def _python_module(args: list[str]) -> str:
    """``pip`` for ``python -W ignore -Im pip install x``; '' without ``-m``."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in _WITH_VALUE:
            i += 2
            continue
        if not a.startswith("-") or a == "-":
            return ""
        if not a.startswith("--"):
            flags, m, glued = a[1:].partition("m")
            if m and not set(flags) & set("cWX"):
                target = glued or (args[i + 1] if i + 1 < len(args) else "")
                return target.split(".")[0]
            if "c" in flags or a.startswith("-c"):
                return ""
        i += 1
    return ""


def have_pytest() -> bool:
    return importlib.util.find_spec("pytest") is not None


def resolve_program(argv: list[str]) -> list[str]:
    """Point ``python``/``pytest`` at the interpreter running this company.

    ``python`` is missing on many Macs and Linux machines (only ``python3``
    exists), which made a correct verify_cmd fail for reasons no agent could fix.
    """
    if not argv:
        return argv
    prog = _program(argv[0])
    if prog in ("python", "python3") and sys.executable:
        return [sys.executable, *argv[1:]]
    if prog == "pytest" and sys.executable and (have_pytest() or not shutil.which("pytest")):
        return [sys.executable, "-m", "pytest", *argv[1:]]
    return argv

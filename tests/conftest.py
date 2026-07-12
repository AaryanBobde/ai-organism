"""Shared test guards.

The dashboard spawns the scheduler worker as a *detached* OS process
(``web.app._start_worker`` → ``subprocess.Popen``, the package's only Popen
call). Endpoints that nudge the company awake — ``/control/chat``,
``/control/directive``, ``/control/approval/decide``, ``/control/run/start`` —
therefore launch a real, long-lived ``ai-organism run --wait-for-work`` process
whenever a test posts to them.

Those workers outlive the test: pytest deletes the ``tmp_path`` company under
them and they keep polling forever, so a full suite run left a pile of orphaned
python processes on the developer's machine. Individual test modules used to
stub ``Popen`` by hand; the ones that forgot leaked.

This autouse guard intercepts exactly that one spawn and lets every other
subprocess through — ``subprocess.run`` is built on ``Popen`` (and uses it as a
context manager), so a blanket stub would break the tests that shell out to
``git``. Tests that care about the spawn (asserting on argv, pid bookkeeping)
still monkeypatch ``subprocess.Popen`` themselves — their patch is applied
after this one and wins.
"""
from __future__ import annotations

import subprocess

import pytest

# ---------------------------------------------------------------------------
# Register the suite's offline deterministic backend as provider id "mock".
#
# The product ships no mock provider (it confused real users); the registry
# and the gateway expose extension hooks instead, and the suite is their
# first consumer. Registering at conftest import time makes "mock" a valid
# provider id everywhere in-process: save_llm_settings(provider="mock"),
# AI_ORGANISM_BACKEND=mock, build_gateway("mock"), model tiers on "mock".
# ---------------------------------------------------------------------------
import sys as _sys
from pathlib import Path as _Path

if str(_Path(__file__).parent) not in _sys.path:  # make `mock_llm` importable
    _sys.path.insert(0, str(_Path(__file__).parent))

from mock_llm import MockBackend  # noqa: E402

from ai_organism.llm.gateway import register_backend_kind
from ai_organism.llm.providers import Provider, register_provider

register_provider(Provider(
    id="mock", label="Mock (test suite)", kind="mock",
    default_model="mock", requires_key=False,
    notes="Deterministic offline backend registered by tests/conftest.py.",
))
register_backend_kind("mock", lambda resolved: MockBackend())

_REAL_POPEN = subprocess.Popen


class _NoopProc:
    """Stands in for a spawned worker: just enough surface for _start_worker."""

    pid = 424242

    def poll(self):  # pragma: no cover - defensive
        return None

    def wait(self, timeout=None):  # pragma: no cover - defensive
        return 0


def _is_worker_spawn(args) -> bool:
    """True for `<python> -m ai_organism run ...` — the detached worker."""
    argv = args[0] if args else None
    if not isinstance(argv, (list, tuple)):
        return False
    parts = [str(a) for a in argv]
    return "ai_organism" in parts and "run" in parts


@pytest.fixture(autouse=True)
def _no_detached_workers(monkeypatch: pytest.MonkeyPatch):
    """Never let a test fork a real background scheduler worker."""

    def _guarded_popen(*args, **kwargs):
        if _is_worker_spawn(args):
            return _NoopProc()
        return _REAL_POPEN(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _guarded_popen, raising=True)

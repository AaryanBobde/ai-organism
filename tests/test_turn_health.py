"""The overview's turn-health banner.

A worker can be "running" while every single turn fails (exhausted free-tier
quota, retired model, revoked key). The dashboard used to look busy and say
nothing — the founder saw agents, tasks and a green worker pill while no work
happened at all. The overview must call this out loudly.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.config import load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.org import OrgRegistry
from ai_organism.storage.paths import Paths

GEMINI_429 = (
    "HTTPStatusError: Client error '429 Too Many Requests' for url "
    "'https://generativelanguage.googleapis.com/v1beta/openai/chat/completions'"
)


@pytest.fixture()
def workspace(tmp_path: Path, monkeypatch) -> Paths:
    monkeypatch.delenv("AI_ORGANISM_BACKEND", raising=False)
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    seed_default_org(p, OrgRegistry(p.db_path), load_role_templates(p.roles_dir))
    return p


def _client(ws: Paths):
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from ai_organism.web.app import build_app
    return TestClient(build_app(ws), raise_server_exceptions=True)


def _add_run(ws: Paths, status: str, error: str | None = None) -> None:
    with connect(ws.db_path) as c:
        c.execute(
            "INSERT INTO turn_runs (agent_id, started_ts, finished_ts, status, error) "
            "VALUES ('ada', '2026-07-12T05:00:00+00:00', "
            "'2026-07-12T05:00:03+00:00', ?, ?)",
            (status, error),
        )


def _status_partial(ws: Paths) -> str:
    return _client(ws).get("/overview/status.partial").text


def test_healthy_org_shows_no_banner(workspace: Paths) -> None:
    _add_run(workspace, "done")
    _add_run(workspace, "done")
    assert "agents stuck" not in _status_partial(workspace)


def test_single_failure_is_not_a_crisis(workspace: Paths) -> None:
    _add_run(workspace, "done")
    _add_run(workspace, "failed", GEMINI_429)
    assert "agents stuck" not in _status_partial(workspace)


def test_consecutive_failures_raise_the_banner(workspace: Paths) -> None:
    _add_run(workspace, "failed", GEMINI_429)
    _add_run(workspace, "failed", GEMINI_429)
    _add_run(workspace, "failed", GEMINI_429)
    page = _status_partial(workspace)
    assert "agents stuck" in page
    assert "last 3 agent turns failed" in page
    # A Gemini quota 429 gets the actionable explanation, not a raw traceback.
    assert "quota" in page
    assert "Settings" in page


def test_in_flight_run_does_not_hide_the_banner(workspace: Paths) -> None:
    _add_run(workspace, "failed", GEMINI_429)
    _add_run(workspace, "failed", GEMINI_429)
    _add_run(workspace, "running")  # newest row: a turn currently executing
    assert "agents stuck" in _status_partial(workspace)


def test_a_completed_turn_clears_the_banner(workspace: Paths) -> None:
    _add_run(workspace, "failed", GEMINI_429)
    _add_run(workspace, "failed", GEMINI_429)
    _add_run(workspace, "done")  # newest: the org recovered
    assert "agents stuck" not in _status_partial(workspace)


def test_crashed_counts_as_failed(workspace: Paths) -> None:
    _add_run(workspace, "crashed")
    _add_run(workspace, "failed", GEMINI_429)
    assert "agents stuck" in _status_partial(workspace)


def test_auth_errors_point_at_the_key(workspace: Paths) -> None:
    err = "HTTPStatusError: Client error '401 Unauthorized' for url 'https://api.openai.com/v1/chat/completions'"
    _add_run(workspace, "failed", err)
    _add_run(workspace, "failed", err)
    page = _status_partial(workspace)
    assert "agents stuck" in page
    assert "API key" in page

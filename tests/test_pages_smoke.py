"""Every dashboard page renders. A route that 500s on an ordinary company is
a product break a founder WILL hit — this walks all of them, plus the htmx
partials and JSON APIs the pages poll."""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.config import load_role_templates
from ai_organism.control import ControlState
from ai_organism.db import init_db
from ai_organism.org import OrgRegistry
from ai_organism.storage.paths import Paths
from ai_organism.tasks import TaskRegistry

PAGES = [
    "/", "/organism", "/tasks", "/deliverables", "/habitat", "/economy",
    "/chat", "/escalations", "/approvals", "/messages",
    "/evolution", "/lineage", "/ecosystem", "/org",
    "/audit", "/settings",
    "/welcome", "/welcome?step=2", "/welcome?step=3",
]
PARTIALS = [
    "/vitals.partial", "/overview/status.partial",
    "/lifecycle.partial", "/turns.partial",
]
APIS = ["/api/v1/vitals", "/api/v1/organism"]


@pytest.fixture()
def workspace(tmp_path: Path, monkeypatch) -> Paths:
    monkeypatch.delenv("AI_ORGANISM_BACKEND", raising=False)
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    seed_default_org(p, OrgRegistry(p.db_path), load_role_templates(p.roles_dir))
    ControlState(p.db_path).set("onboarding", "done")
    return p


def _client(ws: Paths):
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from ai_organism.web.app import build_app
    return TestClient(build_app(ws), raise_server_exceptions=True)


@pytest.mark.parametrize("path", PAGES + PARTIALS + APIS)
def test_page_renders(workspace: Paths, path: str) -> None:
    r = _client(workspace).get(path)
    assert r.status_code == 200, f"{path} -> {r.status_code}"


def test_agent_and_task_detail_pages(workspace: Paths) -> None:
    reg = OrgRegistry(workspace.db_path)
    agent = reg.all_active()[0]
    task = TaskRegistry(workspace.db_path).create(
        title="smoke task", creator_id=None, owner_id=agent.id)
    client = _client(workspace)
    assert client.get(f"/agent/{agent.id}").status_code == 200
    assert client.get(f"/task/{task.id}").status_code == 200


def test_unknown_detail_pages_404_cleanly(workspace: Paths) -> None:
    client = _client(workspace)
    assert client.get("/agent/nobody").status_code in (200, 404)
    assert client.get("/task/tk-missing").status_code in (200, 404)

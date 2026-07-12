"""Lifecycle feed (audit_log → biological narrative) and the living roster."""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.config import load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.lifecycle import recent_events
from ai_organism.org import OrgRegistry
from ai_organism.storage.paths import Paths
from ai_organism.util import write_audit


@pytest.fixture()
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _seed(ws: Paths) -> dict[str, str]:
    roles = load_role_templates(ws.roles_dir)
    return seed_default_org(ws, OrgRegistry(ws.db_path), roles)


def test_hire_events_render_as_births(workspace: Paths) -> None:
    _seed(workspace)  # seeding writes hire audit rows
    events = recent_events(workspace.db_path)
    assert events, "expected seeded hires to show as life events"
    born = [e for e in events if e["kind"] == "born"]
    assert born
    assert "was born into the org" in born[0]["text"]
    assert born[0]["icon"] == "🐣"


def test_breed_and_fire_and_promotion_render(workspace: Paths) -> None:
    ids = _seed(workspace)
    ceo = next(iter(ids.values()))
    with connect(workspace.db_path) as c:
        write_audit(c, event="organism.breed", actor_id=None,
                    payload={"role": "engineer", "child_id": 9})
        write_audit(c, event="fire", actor_id=None,
                    payload={"agent_id": ceo, "reason": "low fitness"})
        write_audit(c, event="promotion.applied", actor_id=None,
                    payload={"agent_id": ceo, "kind": "promote"})
    kinds = {e["kind"] for e in recent_events(workspace.db_path, limit=50)}
    assert {"evolved", "fired", "promoted"} <= kinds
    texts = " ".join(e["text"] for e in recent_events(workspace.db_path, limit=50))
    assert "genome was bred" in texts
    assert "was let go" in texts


def test_genesis_genome_is_hidden_as_noise(workspace: Paths) -> None:
    _seed(workspace)
    with connect(workspace.db_path) as c:
        write_audit(c, event="genome.create", actor_id=None,
                    payload={"role": "engineer", "generation": 0})
    # generation-0 (genesis) genome.create must not appear in the feed.
    assert all("DNA evolved" not in e["text"] for e in recent_events(workspace.db_path))


def test_plumbing_events_are_excluded(workspace: Paths) -> None:
    _seed(workspace)
    with connect(workspace.db_path) as c:
        write_audit(c, event="gateway.lock.swept", actor_id=None, payload={})
        write_audit(c, event="organism.tick", actor_id=None, payload={})
    assert all(e["kind"] not in ("", "tick") for e in recent_events(workspace.db_path))


# ---- dashboard surfaces ---------------------------------------------------

def _client(ws: Paths):
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from ai_organism.web.app import build_app
    return TestClient(build_app(ws), raise_server_exceptions=True)


def test_lifecycle_partial_renders_and_is_embedded(workspace: Paths) -> None:
    _seed(workspace)
    from ai_organism.control import ControlState
    ControlState(workspace.db_path).set("onboarding", "done")  # skip the guide
    client = _client(workspace)
    partial = client.get("/lifecycle.partial")
    assert partial.status_code == 200
    assert "life-feed" in partial.text
    assert "was born" in partial.text
    # Overview embeds the live poller.
    assert "/lifecycle.partial" in client.get("/").text


def test_org_living_roster_shows_generation_and_fitness(workspace: Paths) -> None:
    ids = _seed(workspace)
    ceo = next(iter(ids.values()))
    with connect(workspace.db_path) as c:
        c.execute("INSERT INTO kpis (agent_id, period, metric, value) VALUES (?,?,?,?)",
                  (ceo, "P0001", "composite", 0.82))
    org = _client(workspace).get("/org").text
    assert "Living Roster" in org
    assert "health-dot" in org
    assert "82%" in org           # fitness rendered
    assert "health-good" in org   # 0.82 → good health dot

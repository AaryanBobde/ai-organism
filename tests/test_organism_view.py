"""Living-canvas graph: organism_graph() shape + the /organism page & API."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.config import load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.graph import FOUNDER_ID, organism_graph
from ai_organism.org import OrgRegistry
from ai_organism.storage.paths import Paths
from ai_organism.util import now_iso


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


def test_graph_has_founder_plus_agents_and_reporting_edges(workspace: Paths) -> None:
    _seed(workspace)
    g = organism_graph(workspace.db_path)
    ids = {n["id"] for n in g["nodes"]}
    assert FOUNDER_ID in ids
    founders = [n for n in g["nodes"] if n["kind"] == "founder"]
    assert len(founders) == 1
    # Every agent has exactly one incoming reporting edge.
    agent_ids = [n["id"] for n in g["nodes"] if n["kind"] == "agent"]
    targets = [e["target"] for e in g["edges"]]
    assert sorted(targets) == sorted(agent_ids)
    # Top-of-tree agents report to the Founder.
    assert any(e["source"] == FOUNDER_ID for e in g["edges"])


def test_flows_map_null_endpoints_to_founder(workspace: Paths) -> None:
    ids = _seed(workspace)
    ceo = next(iter(ids.values()))
    with connect(workspace.db_path) as c:
        c.execute("INSERT INTO messages (ts,sender_id,recipient_id,kind,body) "
                  "VALUES (?,?,?,?,?)", (now_iso(), None, ceo, "directive", "go"))
        c.execute("INSERT INTO messages (ts,sender_id,recipient_id,kind,body) "
                  "VALUES (?,?,?,?,?)", (now_iso(), ceo, None, "escalation", "help"))
    g = organism_graph(workspace.db_path)
    kinds = {f["kind"]: f for f in g["flows"]}
    assert kinds["directive"]["source"] == FOUNDER_ID  # founder → CEO
    assert kinds["directive"]["target"] == ceo
    assert kinds["escalation"]["target"] == FOUNDER_ID  # CEO → founder
    # Flows are oldest→newest for ordered animation.
    assert g["flows"][0]["id"] < g["flows"][-1]["id"]


def test_pulse_reflects_recent_turns(workspace: Paths) -> None:
    ids = _seed(workspace)
    ceo = next(iter(ids.values()))
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    fresh = (now - timedelta(seconds=30)).isoformat(timespec="microseconds")
    with connect(workspace.db_path) as c:
        c.execute("INSERT INTO turns (ts,agent_id,prompt_tokens,output_tokens,"
                  "duration_ms,backend) VALUES (?,?,?,?,?,?)",
                  (fresh, ceo, 1, 1, 1, "mock"))
    g = organism_graph(workspace.db_path, now=now, pulse_window_s=120)
    pulsing = {n["id"] for n in g["nodes"] if n.get("pulse")}
    assert ceo in pulsing
    # An old turn does not pulse.
    g2 = organism_graph(workspace.db_path, now=now + timedelta(hours=1),
                        pulse_window_s=120)
    assert not any(n.get("pulse") for n in g2["nodes"])


def test_health_from_composite_kpi(workspace: Paths) -> None:
    ids = _seed(workspace)
    a = list(ids.values())
    with connect(workspace.db_path) as c:
        c.execute("INSERT INTO kpis (agent_id,period,metric,value) VALUES (?,?,?,?)",
                  (a[0], "P0001", "composite", 0.9))   # good
        c.execute("INSERT INTO kpis (agent_id,period,metric,value) VALUES (?,?,?,?)",
                  (a[1], "P0001", "composite", 0.5))   # fair
        c.execute("INSERT INTO kpis (agent_id,period,metric,value) VALUES (?,?,?,?)",
                  (a[2], "P0001", "composite", 0.2))   # poor
    by_id = {n["id"]: n for n in organism_graph(workspace.db_path)["nodes"]}
    assert by_id[a[0]]["health"] == "good"
    assert by_id[a[1]]["health"] == "fair"
    assert by_id[a[2]]["health"] == "poor"
    assert by_id[a[3]]["health"] == "unknown"  # no KPI yet


def test_empty_db_has_only_founder(workspace: Paths) -> None:
    g = organism_graph(workspace.db_path)
    assert [n["id"] for n in g["nodes"]] == [FOUNDER_ID]
    assert g["edges"] == []
    assert g["flows"] == []


def test_organism_page_and_api(workspace: Paths) -> None:
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from ai_organism.web.app import build_app
    _seed(workspace)
    client = TestClient(build_app(workspace), raise_server_exceptions=True)
    page = client.get("/organism")
    assert page.status_code == 200
    assert "organism-canvas" in page.text
    assert ">Organism<" in page.text  # nav link present
    api = client.get("/api/v1/organism")
    assert api.status_code == 200
    data = api.json()
    assert {"nodes", "edges", "flows", "founder_id"} <= set(data)

"""Playground mode: multi-tenant create/join/dispatch, guardrails, expiry."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ai_organism.storage.paths import Paths
from ai_organism.web.playground import (
    Playground,
    PlaygroundError,
    build_playground,
)


def _client(dispatcher):
    fastapi = pytest.importorskip("fastapi.testclient")
    return fastapi.TestClient(dispatcher, raise_server_exceptions=True)


def test_create_tenant_seeds_a_guarded_company(tmp_path: Path) -> None:
    pg = Playground(tmp_path, backend="mock", token_budget=12_345)
    tid = pg.create_tenant("Sundial Labs", "Tell time with shadows.")
    assert tid.startswith("sundial-labs-")

    p = Paths(root=pg.tenant_dir(tid))
    assert p.db_path.is_file()

    from ai_organism.config import CompanyConfig
    cfg = CompanyConfig.load(p.company_yaml)
    assert cfg.name == "Sundial Labs"
    assert cfg.mission == "Tell time with shadows."
    assert cfg.tokens_per_day_global == 12_345
    assert cfg.web_tools_enabled is False  # no outbound fetches from the host
    assert cfg.shell_tools_enabled is False  # visitors must not run code on the host

    from ai_organism.org import OrgRegistry
    assert len(OrgRegistry(p.db_path).all_active()) >= 5  # seeded org

    from ai_organism.llm.settings import load_llm_settings
    saved = load_llm_settings(p.db_path)
    assert saved is not None and saved.provider == "mock"


def test_capacity_cap_refuses_creation(tmp_path: Path) -> None:
    pg = Playground(tmp_path, max_tenants=1)
    pg.create_tenant("First Co")
    with pytest.raises(PlaygroundError, match="capacity"):
        pg.create_tenant("Second Co")


def test_web_flow_create_then_drive_dashboard(tmp_path: Path) -> None:
    client = _client(build_playground(tmp_path, max_tenants=5))

    # Without a tenant cookie, the dashboard paths bounce to the landing page.
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "/playground"
    assert "Grow your own AI company" in client.get("/playground").text

    # Create → cookie set → "/" now serves this tenant's real dashboard.
    r = client.post("/playground/create",
                    data={"name": "Acme Rockets", "mission": "Ship rockets."})
    assert r.status_code == 200
    assert "Acme Rockets" in r.text            # tenant Overview, not the landing page
    assert client.cookies.get("ai_org_tenant")

    # The rest of the founder console works through the dispatcher untouched.
    assert "Work" in client.get("/tasks").text
    assert client.get("/chat").status_code == 200
    assert "Acme Rockets" in client.get("/playground").text  # listed as yours


def test_two_tenants_are_isolated_and_join_switches(tmp_path: Path) -> None:
    dispatcher = build_playground(tmp_path, max_tenants=5)
    client = _client(dispatcher)

    client.post("/playground/create", data={"name": "Alpha Co", "mission": ""})
    tid_a = client.cookies.get("ai_org_tenant")
    client.post("/playground/create", data={"name": "Beta Co", "mission": ""})

    home = client.get("/").text
    assert "Beta Co" in home and "Alpha Co" not in home

    # The /join capability link switches back to Alpha.
    client.get(f"/join/{tid_a}")
    home = client.get("/").text
    assert "Alpha Co" in home and "Beta Co" not in home

    # A bogus tenant id bounces to the landing page with a message.
    r = client.get("/join/definitely-not-real-000000", follow_redirects=False)
    assert r.status_code == 303 and "/playground" in r.headers["location"]


def test_create_at_capacity_shows_friendly_error(tmp_path: Path) -> None:
    client = _client(build_playground(tmp_path, max_tenants=1))
    client.post("/playground/create", data={"name": "Only Co", "mission": ""})
    r = client.post("/playground/create", data={"name": "Too Many", "mission": ""},
                    follow_redirects=False)
    assert r.status_code == 303 and "err=" in r.headers["location"]
    assert "capacity" in client.get(r.headers["location"]).text


def test_sweep_dissolves_expired_tenants(tmp_path: Path) -> None:
    pg = Playground(tmp_path, ttl_hours=1.0)
    tid = pg.create_tenant("Mayfly Co")
    keep = pg.create_tenant("Evergreen Co")

    meta_path = pg.tenant_dir(tid) / "playground.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["created"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(
        timespec="seconds")
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    removed = pg.sweep()
    assert removed == [tid]
    assert not pg.tenant_dir(tid).exists()
    assert pg.exists(keep)


def _age_tenant(pg: Playground, tid: str, hours: float) -> None:
    meta_path = pg.tenant_dir(tid) / "playground.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["created"] = (datetime.now(timezone.utc) - timedelta(hours=hours)
                       ).isoformat(timespec="seconds")
    meta_path.write_text(json.dumps(meta), encoding="utf-8")


def test_claimed_tenant_survives_sweep_until_released(tmp_path: Path) -> None:
    pg = Playground(tmp_path, ttl_hours=1.0)
    tid = pg.create_tenant("Heirloom Co")
    assert pg.claim_tenant(tid)
    _age_tenant(pg, tid, hours=48)

    assert pg.sweep() == []            # kept → never dissolves
    assert pg.exists(tid)
    assert pg.meta(tid)["claimed"] is True

    assert pg.claim_tenant(tid, claimed=False)   # release
    # sweep() tolerates a transiently-held Windows file lock ("next sweep
    # gets it"), so assert eventual — not instant — removal.
    removed: list[str] = []
    for _ in range(20):
        removed += pg.sweep()
        if removed:
            break
        time.sleep(0.15)
    assert removed == [tid]                   # now it ages out normally
    assert not pg.exists(tid)
    assert not pg.claim_tenant("no-such-tenant-000000")


def test_per_ip_throttle_on_creation(tmp_path: Path) -> None:
    client = _client(build_playground(tmp_path, max_tenants=20))
    for i in range(3):
        r = client.post("/playground/create",
                        data={"name": f"Rapid Co {i}", "mission": ""},
                        follow_redirects=False)
        assert r.status_code == 303 and "err=" not in r.headers["location"]

    # Fourth from the same IP inside the window: refused politely.
    r = client.post("/playground/create", data={"name": "Rapid Co 3", "mission": ""},
                    follow_redirects=False)
    assert r.status_code == 303 and "err=" in r.headers["location"]
    assert "quickly" in client.get(r.headers["location"]).text

    # A different network address (Caddy's X-Forwarded-For) is not affected.
    r = client.post("/playground/create", data={"name": "Elsewhere Co", "mission": ""},
                    headers={"x-forwarded-for": "203.0.113.9"},
                    follow_redirects=False)
    assert "err=" not in r.headers["location"]


def test_per_ip_throttle_on_signup(tmp_path: Path) -> None:
    client = _client(build_playground(tmp_path, max_tenants=5))
    for i in range(5):
        client.post("/playground/logout")
        r = client.post("/playground/signup",
                        data={"email": f"u{i}@example.com",
                              "password": "long-enough-pass"},
                        follow_redirects=False)
        assert "err=" not in r.headers["location"]
    r = client.post("/playground/signup",
                    data={"email": "u6@example.com", "password": "long-enough-pass"},
                    follow_redirects=False)
    assert "err=" in r.headers["location"]


def test_claim_endpoint_marks_and_lists_kept(tmp_path: Path) -> None:
    client = _client(build_playground(tmp_path, max_tenants=5))
    client.post("/playground/create", data={"name": "Pinboard Co", "mission": ""})
    tid = client.cookies.get("ai_org_tenant")

    # Keeping requires an account: anonymous keep is refused with a hint.
    r = client.post("/playground/claim", data={"tid": tid, "keep": "1"},
                    follow_redirects=False)
    assert r.status_code == 303 and "err=" in r.headers["location"]

    client.post("/playground/signup",
                data={"email": "pin@example.com", "password": "hunter2hunter2"})
    r = client.post("/playground/claim", data={"tid": tid, "keep": "1"})
    assert r.status_code == 200
    body = client.get("/playground").text
    assert "kept" in body and "release" in body

    client.post("/playground/claim", data={"tid": tid, "keep": "0"})
    assert "📌 keep" in client.get("/playground").text


def test_showcase_tour_is_seeded_and_read_only(tmp_path: Path) -> None:
    dispatcher = build_playground(tmp_path, max_tenants=1, showcase=True)
    client = _client(dispatcher)

    page = client.get("/playground").text
    assert "Tour a living company" in page
    # The tour never eats a visitor slot (cap is 1, tour already exists).
    r = client.post("/playground/create", data={"name": "Real Co", "mission": ""},
                    follow_redirects=False)
    assert "err=" not in r.headers["location"]

    viewer = _client(dispatcher)
    viewer.get("/playground/tour")
    body = viewer.get("/").text
    assert "Sundial Labs" in body
    # An already-lived organism, not a blank canvas.
    assert viewer.get("/evolution").status_code == 200
    assert viewer.get("/tasks").status_code == 200

    # Read-only for everyone: no steering, no settings, no keeping.
    assert viewer.post("/control/chat",
                       data={"body": "hi", "to": ""}).status_code == 403
    assert viewer.get("/settings").status_code == 403
    viewer.post("/playground/signup",
                data={"email": "eve@example.com", "password": "malicious-999"})
    r = viewer.post("/playground/claim", data={"tid": "showcase", "keep": "1"},
                    follow_redirects=False)
    assert "err=" in r.headers["location"]
    assert dispatcher.pg.owner_of("showcase") == ""

    # /join/showcase funnels into the tour instead of granting control.
    r = viewer.get("/join/showcase", follow_redirects=False)
    assert r.headers["location"] == "/playground/tour"

    # The tour survives sweeps and is not listed among "your companies".
    dispatcher.pg.sweep()
    assert dispatcher.pg.exists("showcase")
    assert "guided tour" not in viewer.get("/playground").text

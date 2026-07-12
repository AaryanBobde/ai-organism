"""Playground accounts: signup/login, tenant ownership, cross-browser access."""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.web.accounts import (
    AccountError,
    AccountStore,
    _hash_password,
    _verify_password,
)
from ai_organism.web.playground import build_playground


def _client(dispatcher):
    fastapi = pytest.importorskip("fastapi.testclient")
    return fastapi.TestClient(dispatcher, raise_server_exceptions=True)


# ---- AccountStore ------------------------------------------------------------


def test_password_hash_roundtrip_and_tamper() -> None:
    stored = _hash_password("correct horse battery")
    assert _verify_password("correct horse battery", stored)
    assert not _verify_password("wrong horse", stored)
    assert not _verify_password("correct horse battery", "garbage")
    assert not _verify_password("correct horse battery", "")


def test_signup_validation_and_duplicates(tmp_path: Path) -> None:
    store = AccountStore(tmp_path / "accounts.sqlite")
    assert store.create_user("  Ada@Example.COM ", "lovelace-1842") == "ada@example.com"
    with pytest.raises(AccountError, match="already has an account"):
        store.create_user("ada@example.com", "another-pass-123")
    with pytest.raises(AccountError, match="email"):
        store.create_user("not-an-email", "long-enough-pass")
    with pytest.raises(AccountError, match="8"):
        store.create_user("bob@example.com", "short")


def test_login_sessions_and_logout(tmp_path: Path) -> None:
    store = AccountStore(tmp_path / "accounts.sqlite")
    store.create_user("ada@example.com", "lovelace-1842")

    assert store.authenticate("ADA@example.com", "lovelace-1842") == "ada@example.com"
    assert store.authenticate("ada@example.com", "wrong") == ""
    assert store.authenticate("ghost@example.com", "whatever-pass") == ""

    token = store.create_session("ada@example.com")
    assert store.session_email(token) == "ada@example.com"
    assert store.session_email("bogus-token") == ""
    assert store.session_email("") == ""

    store.end_session(token)
    assert store.session_email(token) == ""


def test_expired_session_is_dead(tmp_path: Path) -> None:
    store = AccountStore(tmp_path / "accounts.sqlite", session_ttl_days=-1.0)
    store.create_user("ada@example.com", "lovelace-1842")
    token = store.create_session("ada@example.com")
    assert store.session_email(token) == ""


def test_login_throttle_locks_out(tmp_path: Path) -> None:
    store = AccountStore(tmp_path / "accounts.sqlite")
    store.create_user("ada@example.com", "lovelace-1842")
    for _ in range(5):
        assert store.authenticate("ada@example.com", "wrong") == ""
    with pytest.raises(AccountError, match="Too many"):
        store.authenticate("ada@example.com", "lovelace-1842")


# ---- web flows ---------------------------------------------------------------


def test_signed_in_creation_is_owned_kept_and_follows_the_account(
        tmp_path: Path) -> None:
    dispatcher = build_playground(tmp_path, max_tenants=5)
    browser1 = _client(dispatcher)

    browser1.post("/playground/signup",
                  data={"email": "ada@example.com", "password": "lovelace-1842"})
    browser1.post("/playground/create",
                  data={"name": "Analytical Engines", "mission": ""})
    tid = browser1.cookies.get("ai_org_tenant")

    pg = dispatcher.pg
    meta = pg.meta(tid)
    assert meta["owner"] == "ada@example.com"
    assert meta["claimed"] is True          # owned ⇒ kept from birth
    assert "🔐 yours" in browser1.get("/playground").text

    # "Another browser": fresh client, no cookies. Logging in is enough —
    # the company is listed again and opens; no join link needed.
    browser2 = _client(dispatcher)
    assert "Analytical Engines" not in browser2.get("/playground").text
    browser2.post("/playground/login",
                  data={"email": "ada@example.com", "password": "lovelace-1842"})
    assert "Analytical Engines" in browser2.get("/playground").text
    browser2.get(f"/join/{tid}")
    assert "Analytical Engines" in browser2.get("/").text


def test_owned_company_is_closed_to_strangers(tmp_path: Path) -> None:
    dispatcher = build_playground(tmp_path, max_tenants=5)
    owner = _client(dispatcher)
    owner.post("/playground/signup",
               data={"email": "ada@example.com", "password": "lovelace-1842"})
    owner.post("/playground/create", data={"name": "Vault Co", "mission": ""})
    tid = owner.cookies.get("ai_org_tenant")

    # Anonymous stranger with the join link: refused.
    stranger = _client(dispatcher)
    r = stranger.get(f"/join/{tid}", follow_redirects=False)
    assert r.status_code == 303 and "err=" in r.headers["location"]

    # Stranger forging the tenant cookie: the dispatcher refuses per request.
    stranger.cookies.set("ai_org_tenant", tid)
    r = stranger.get("/", follow_redirects=False)
    assert r.status_code == 303 and "/playground" in r.headers["location"]
    assert "Vault Co" not in stranger.get("/playground").text

    # A different signed-in account is just as locked out.
    other = _client(dispatcher)
    other.post("/playground/signup",
               data={"email": "eve@example.com", "password": "malicious-999"})
    r = other.get(f"/join/{tid}", follow_redirects=False)
    assert r.status_code == 303 and "err=" in r.headers["location"]

    # The owner still walks right in.
    assert "Vault Co" in owner.get("/").text


def test_keeping_an_anonymous_company_locks_it_to_the_account(
        tmp_path: Path) -> None:
    dispatcher = build_playground(tmp_path, max_tenants=5)
    client = _client(dispatcher)
    client.post("/playground/create", data={"name": "Drifter Co", "mission": ""})
    tid = client.cookies.get("ai_org_tenant")
    assert dispatcher.pg.owner_of(tid) == ""

    client.post("/playground/signup",
                data={"email": "ada@example.com", "password": "lovelace-1842"})
    client.post("/playground/claim", data={"tid": tid, "keep": "1"})
    assert dispatcher.pg.owner_of(tid) == "ada@example.com"
    assert dispatcher.pg.meta(tid)["claimed"] is True

    # Now the old capability link alone no longer opens it.
    stranger = _client(dispatcher)
    r = stranger.get(f"/join/{tid}", follow_redirects=False)
    assert "err=" in r.headers["location"]

    # Another account cannot keep/release someone else's company.
    other = _client(dispatcher)
    other.post("/playground/signup",
               data={"email": "eve@example.com", "password": "malicious-999"})
    r = other.post("/playground/claim", data={"tid": tid, "keep": "0"},
                   follow_redirects=False)
    assert "err=" in r.headers["location"]
    assert dispatcher.pg.meta(tid)["claimed"] is True


def test_wrong_password_and_logout_flows(tmp_path: Path) -> None:
    dispatcher = build_playground(tmp_path, max_tenants=5)
    client = _client(dispatcher)
    client.post("/playground/signup",
                data={"email": "ada@example.com", "password": "lovelace-1842"})
    assert "sign out" in client.get("/playground").text

    client.post("/playground/logout")
    assert "sign out" not in client.get("/playground").text

    r = client.post("/playground/login",
                    data={"email": "ada@example.com", "password": "nope-nope-nope"},
                    follow_redirects=False)
    assert "err=" in r.headers["location"]
    assert "Wrong email or password" in client.get(r.headers["location"]).text

    client.post("/playground/login",
                data={"email": "ada@example.com", "password": "lovelace-1842"})
    assert "ada@example.com" in client.get("/playground").text


# ---- spectator links -----------------------------------------------------------


def test_watch_link_gives_read_only_access(tmp_path: Path) -> None:
    dispatcher = build_playground(tmp_path, max_tenants=5)
    owner = _client(dispatcher)
    owner.post("/playground/signup",
               data={"email": "ada@example.com", "password": "lovelace-1842"})
    owner.post("/playground/create", data={"name": "Stagecraft Co", "mission": ""})
    tid = owner.cookies.get("ai_org_tenant")
    token = dispatcher.pg.watch_token(tid)
    assert token

    viewer = _client(dispatcher)
    viewer.get(f"/watch/{tid}/{token}")
    # Sees the dashboard of an account-owned company without any session…
    assert "Stagecraft Co" in viewer.get("/").text
    assert viewer.get("/tasks").status_code == 200
    # …but cannot steer, and cannot read Settings.
    r = viewer.post("/control/chat", data={"body": "hi", "to": ""})
    assert r.status_code == 403 and "spectator" in r.text
    assert viewer.get("/settings").status_code == 403
    r = viewer.post("/control/run/start")
    assert r.status_code == 403

    # A bogus token gets nothing.
    other = _client(dispatcher)
    r = other.get(f"/watch/{tid}/not-the-token", follow_redirects=False)
    assert "err=" in r.headers["location"]
    r = other.get("/", follow_redirects=False)
    assert r.status_code == 307  # never picked up a tenant


def test_watch_link_is_read_only_even_on_unowned_companies(tmp_path: Path) -> None:
    dispatcher = build_playground(tmp_path, max_tenants=5)
    founder = _client(dispatcher)
    founder.post("/playground/create", data={"name": "Openair Co", "mission": ""})
    tid = founder.cookies.get("ai_org_tenant")
    token = dispatcher.pg.watch_token(tid)

    viewer = _client(dispatcher)
    viewer.get(f"/watch/{tid}/{token}")
    assert "Openair Co" in viewer.get("/").text
    assert viewer.post("/control/chat", data={"body": "hi", "to": ""}).status_code == 403

    # The founder (join capability in their cookie list) still has controls.
    assert founder.get("/settings").status_code == 200

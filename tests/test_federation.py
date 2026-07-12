"""Cross-company federation over HTTP."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.bus import MessageBus
from ai_organism.config import load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.org import OrgRegistry
from ai_organism.org.federation import (
    FederationClient, add_peer, generate_token, get_peer, list_peers,
    lookup_result, send_directive_via,
)
from ai_organism.storage.paths import Paths
from ai_organism.web.app import build_app


def _company(tmp_path: Path, name: str) -> Paths:
    p = Paths(root=tmp_path / name)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    roles = load_role_templates(p.roles_dir)
    reg = OrgRegistry(p.db_path)
    seed_default_org(p, reg, roles)
    return p


@pytest.fixture
def two_companies(tmp_path: Path):
    a = _company(tmp_path, "A")
    b = _company(tmp_path, "B")
    return a, b


def test_send_directive_round_trip(two_companies) -> None:
    a, b = two_companies
    # On A's side: register B as a peer with a freshly generated token.
    token = generate_token()
    # B (the receiver) must know the token to authenticate.
    add_peer(db_path=b.db_path, name="A-from-B", base_url="http://A.local",
             token=token)
    # A registers B as its outbound peer with the same token.
    a_peer_b = add_peer(db_path=a.db_path, name="B", base_url="http://B.local",
                        token=token)

    # Build B's app, wire a TestClient transport into A's federation client.
    b_app = build_app(b)
    b_client = TestClient(b_app)
    fed_client = FederationClient(peer=a_peer_b,
                                   post=b_client.post, get=b_client.get)

    outbox_id, request_id, payload = send_directive_via(
        db_path=a.db_path, peer=a_peer_b, body="please prototype X",
        subject="cross-company test", client=fed_client, sender_id=None,
    )
    assert request_id is not None
    assert payload.get("accepted") is True

    # B should now have a directive message in its bus.
    with connect(b.db_path) as c:
        row = c.execute(
            "SELECT id, kind, subject, body FROM messages "
            "WHERE kind='directive' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert row is not None
    assert "please prototype X" in row["body"]
    assert "cross-company test" in (row["subject"] or "")

    # Result endpoint should report 'pending' (no reply yet).
    pending = lookup_result(db_path=b.db_path, request_id=request_id)
    assert pending["status"] in ("pending",)

    # Simulate B's recipient replying.
    bus_b = MessageBus(b.db_path)
    with connect(b.db_path) as c:
        recipient_id = c.execute(
            "SELECT recipient_id FROM messages WHERE id=?", (row["id"],)
        ).fetchone()["recipient_id"]
    bus_b.send(sender_id=recipient_id, recipient_id=None, kind="report",
               subject="re: cross-company test", body="prototype done",
               in_reply_to=row["id"])

    ready = lookup_result(db_path=b.db_path, request_id=request_id)
    assert ready["status"] == "ready"
    assert ready["body"] == "prototype done"


def test_bad_token_returns_401_and_audits(two_companies) -> None:
    a, b = two_companies
    # B knows token1; A will send with token2.
    token1 = generate_token()
    token2 = generate_token()
    add_peer(db_path=b.db_path, name="OnlyKnown", base_url="http://A.local",
             token=token1)
    bogus_peer = add_peer(db_path=a.db_path, name="B", base_url="http://B.local",
                          token=token2)
    b_client = TestClient(build_app(b))
    fed_client = FederationClient(peer=bogus_peer, post=b_client.post,
                                   get=b_client.get)
    _outbox_id, request_id, payload = send_directive_via(
        db_path=a.db_path, peer=bogus_peer, body="x", subject=None,
        client=fed_client, sender_id=None,
    )
    assert request_id is None
    # B logged the auth failure.
    with connect(b.db_path) as c:
        row = c.execute(
            "SELECT id FROM audit_log WHERE event='federation.error'"
        ).fetchone()
    assert row is not None


def test_peer_helpers(two_companies) -> None:
    a, _ = two_companies
    add_peer(db_path=a.db_path, name="P1", base_url="http://p1.local",
             token=generate_token())
    add_peer(db_path=a.db_path, name="P2", base_url="http://p2.local",
             token=generate_token())
    assert {p.name for p in list_peers(a.db_path)} == {"P1", "P2"}
    assert get_peer(a.db_path, "P1") is not None
    assert get_peer(a.db_path, "nope") is None


def test_ping_endpoint_authorized(two_companies) -> None:
    _, b = two_companies
    token = generate_token()
    add_peer(db_path=b.db_path, name="A", base_url="http://A.local",
             token=token)
    client = TestClient(build_app(b))
    resp = client.post("/api/v1/federation/ping",
                       headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    # No header -> 401.
    assert client.post("/api/v1/federation/ping").status_code == 401

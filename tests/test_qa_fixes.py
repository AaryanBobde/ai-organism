"""Regression tests for the public-hosting QA fixes.

  * /healthz is reachable without auth even when a dashboard token is set
    (container/LB health checks can't send headers).
  * AI_ORGANISM_DASHBOARD_TOKEN env var configures the dashboard token
    (docker-compose paved path), taking precedence over the token file.
  * Switching LLM provider without re-entering a key clears the stored key
    instead of silently sending it to the new provider's API.
  * Escalations can be answered from the dashboard, closing the loop with a
    founder directive back to the escalating agent.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.bootstrap import write_defaults
from ai_organism.db import connect, init_db
from ai_organism.storage.paths import Paths


@pytest.fixture()
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _client(workspace: Paths):
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    return fastapi.TestClient(build_app(workspace), raise_server_exceptions=False)


# ---- auth ----

def test_healthz_open_when_token_file_set(workspace: Paths) -> None:
    (workspace.data_dir / ".dashboard_token").write_text("secret-xyz", encoding="utf-8")
    client = _client(workspace)
    assert client.get("/healthz").status_code == 200          # no header needed
    assert client.get("/").status_code == 401                 # everything else gated


def test_env_var_token_enforced(workspace: Paths, monkeypatch) -> None:
    monkeypatch.setenv("AI_ORGANISM_DASHBOARD_TOKEN", "env-token-abc")
    client = _client(workspace)
    assert client.get("/").status_code == 401
    assert client.get(
        "/", headers={"Authorization": "Bearer env-token-abc"}
    ).status_code == 200
    assert client.get("/healthz").status_code == 200


def test_env_var_token_precedes_file(workspace: Paths, monkeypatch) -> None:
    (workspace.data_dir / ".dashboard_token").write_text("file-token", encoding="utf-8")
    monkeypatch.setenv("AI_ORGANISM_DASHBOARD_TOKEN", "env-token")
    client = _client(workspace)
    assert client.get(
        "/", headers={"Authorization": "Bearer env-token"}
    ).status_code == 200
    assert client.get(
        "/", headers={"Authorization": "Bearer file-token"}
    ).status_code == 403


def test_no_token_no_auth(workspace: Paths, monkeypatch) -> None:
    monkeypatch.delenv("AI_ORGANISM_DASHBOARD_TOKEN", raising=False)
    client = _client(workspace)
    assert client.get("/").status_code == 200


# ---- provider-switch key hygiene ----

def test_switching_provider_clears_kept_key(workspace: Paths, monkeypatch) -> None:
    # Force the plaintext-DB path so the assertion targets the stored column.
    import ai_organism.llm.settings as s
    monkeypatch.setattr(s, "_keyring", lambda: None)

    s.save_llm_settings(workspace.db_path, provider="openai",
                        api_key="sk-openai-secret")
    saved = s.load_llm_settings(workspace.db_path)
    assert saved is not None and saved.api_key == "sk-openai-secret"

    # Same provider, key omitted → kept.
    s.save_llm_settings(workspace.db_path, provider="openai",
                        model="gpt-4o-mini", api_key=None)
    saved = s.load_llm_settings(workspace.db_path)
    assert saved is not None and saved.api_key == "sk-openai-secret"

    # Different provider, key omitted → cleared, never sent cross-provider.
    s.save_llm_settings(workspace.db_path, provider="anthropic", api_key=None)
    saved = s.load_llm_settings(workspace.db_path)
    assert saved is not None and saved.provider == "anthropic"
    assert saved.api_key == ""
    resolved = s.resolve_backend(workspace.db_path, default_backend="mock")
    assert "sk-openai-secret" not in resolved.api_key


# ---- escalation reply loop ----

def _escalate(workspace: Paths) -> tuple[int, str]:
    """Seed the default org and file an escalation from one of its agents."""
    from ai_organism.bootstrap import seed_default_org
    from ai_organism.bus import MessageBus
    from ai_organism.config import load_role_templates
    from ai_organism.org import OrgRegistry
    reg = OrgRegistry(workspace.db_path)
    name_to_id = seed_default_org(workspace, reg, load_role_templates(workspace.roles_dir))
    sender = next(iter(name_to_id.values()))
    esc_id = MessageBus(workspace.db_path).send(
        sender_id=sender, recipient_id=None, kind="escalation",
        body="Two viable designs; which do we back?", subject="Need a decision",
    )
    return esc_id, sender


def test_escalation_reply_sends_directive(workspace: Paths) -> None:
    esc_id, sender = _escalate(workspace)
    client = _client(workspace)
    r = client.post("/control/escalations/reply",
                    data={"message_id": esc_id, "body": "Back design A."},
                    follow_redirects=False)
    assert r.status_code == 303
    with connect(workspace.db_path) as c:
        row = c.execute(
            "SELECT sender_id, recipient_id, kind, subject, body, in_reply_to "
            "FROM messages WHERE in_reply_to=?", (esc_id,),
        ).fetchone()
    assert row is not None
    assert row["sender_id"] is None                     # from the Founder
    assert row["recipient_id"] == sender                # back to the escalator
    assert row["kind"] == "directive"
    assert row["subject"] == "Re: Need a decision"
    assert row["body"] == "Back design A."


def test_escalations_page_shows_reply_form_then_answer(workspace: Paths) -> None:
    esc_id, _ = _escalate(workspace)
    client = _client(workspace)
    page = client.get("/escalations").text
    assert "/control/escalations/reply" in page          # unanswered → form
    assert "answered" not in page

    client.post("/control/escalations/reply",
                data={"message_id": esc_id, "body": "Back design A."},
                follow_redirects=False)
    page = client.get("/escalations").text
    assert "✓ answered" in page
    assert "Back design A." in page


def test_escalation_reply_validation(workspace: Paths) -> None:
    client = _client(workspace)
    r = client.post("/control/escalations/reply",
                    data={"message_id": 99999, "body": "hello"},
                    follow_redirects=False)
    assert r.status_code == 404
    esc_id, _ = _escalate(workspace)
    r = client.post("/control/escalations/reply",
                    data={"message_id": esc_id, "body": "   "},
                    follow_redirects=False)
    assert r.status_code == 400

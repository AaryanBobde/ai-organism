"""Tests for UI-selectable LLM providers, settings persistence, and hot-reload."""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.bootstrap import write_defaults
from ai_organism.db import init_db
from ai_organism.llm.gateway import build_backend_from_resolved, build_gateway
from ai_organism.llm.providers import PROVIDERS, get_provider
from ai_organism.llm.settings import (
    load_llm_settings,
    resolve_backend,
    resolve_provider,
    save_llm_settings,
)
from ai_organism.storage.paths import Paths


@pytest.fixture()
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


# -------------------- provider registry --------------------

def test_registry_covers_requested_providers() -> None:
    for pid in ("anthropic", "openai", "gemini", "kimi", "glm", "qwen"):
        assert pid in PROVIDERS, pid
        assert get_provider(pid.upper()) is not None  # case-insensitive


def test_registry_entries_are_well_formed() -> None:
    for p in PROVIDERS.values():
        assert p.kind in ("openai", "anthropic", "ollama", "cli", "mock")
        if p.kind == "openai":
            assert p.base_url.startswith("http")
        if p.requires_key:
            assert p.key_env, f"{p.id} requires a key but declares no key_env"


# -------------------- settings persistence --------------------

def test_save_and_load_round_trip(workspace: Paths) -> None:
    assert load_llm_settings(workspace.db_path) is None
    save_llm_settings(workspace.db_path, provider="gemini",
                      model="gemini-1.5-pro", api_key="k-123")
    s = load_llm_settings(workspace.db_path)
    assert s is not None
    assert s.provider == "gemini"
    assert s.model == "gemini-1.5-pro"
    assert s.api_key == "k-123"
    assert s.has_key


def test_save_with_none_key_preserves_existing(workspace: Paths) -> None:
    save_llm_settings(workspace.db_path, provider="openai", api_key="secret")
    # Re-save changing only the model; api_key omitted (None) keeps the secret.
    save_llm_settings(workspace.db_path, provider="openai",
                      model="gpt-4o", api_key=None)
    s = load_llm_settings(workspace.db_path)
    assert s.api_key == "secret"
    assert s.model == "gpt-4o"


def test_provider_key_store_round_trip(workspace: Paths) -> None:
    from ai_organism.llm.settings import load_provider_key, save_provider_key
    assert load_provider_key(workspace.db_path, "anthropic") == ""
    save_provider_key(workspace.db_path, provider="anthropic", api_key="ak-1")
    save_provider_key(workspace.db_path, provider="openai", api_key="ok-2")
    assert load_provider_key(workspace.db_path, "anthropic") == "ak-1"
    assert load_provider_key(workspace.db_path, "openai") == "ok-2"
    # Clearing removes the row.
    save_provider_key(workspace.db_path, provider="openai", api_key="")
    assert load_provider_key(workspace.db_path, "openai") == ""


def test_resolve_for_form_falls_back_to_provider_key_store(workspace: Paths) -> None:
    """A tier provider that is NOT the default backend still finds its key."""
    from ai_organism.llm.settings import resolve_for_form, save_provider_key
    save_llm_settings(workspace.db_path, provider="openai", api_key="default-key")
    save_provider_key(workspace.db_path, provider="anthropic", api_key="tier-key")
    # Same provider as the settings row → the settings key wins.
    assert resolve_for_form(workspace.db_path, "openai").api_key == "default-key"
    # A different provider → the per-provider store supplies the key.
    assert resolve_for_form(workspace.db_path, "anthropic").api_key == "tier-key"


def test_resolve_for_form_prefers_the_saved_model(workspace: Paths) -> None:
    """A model-less tier must run on the model the founder chose in Settings.

    Regression: it used the shipped provider default instead, so tiers with
    empty ``model:`` silently discarded the saved choice — and when the
    shipped default lost its free-tier quota, every turn 429'd even though
    Settings named a perfectly working model.
    """
    from ai_organism.llm.providers import get_provider
    from ai_organism.llm.settings import resolve_for_form
    save_llm_settings(workspace.db_path, provider="gemini",
                      model="gemini-3.1-flash-lite", api_key="k")
    assert resolve_for_form(workspace.db_path, "gemini").model == "gemini-3.1-flash-lite"
    # A different provider still gets its own registry default.
    assert (resolve_for_form(workspace.db_path, "openai").model
            == get_provider("openai").default_model)


def test_resolve_for_form_saved_blank_model_keeps_provider_default(workspace: Paths) -> None:
    from ai_organism.llm.providers import get_provider
    from ai_organism.llm.settings import resolve_for_form
    save_llm_settings(workspace.db_path, provider="gemini", model="", api_key="k")
    assert (resolve_for_form(workspace.db_path, "gemini").model
            == get_provider("gemini").default_model)


def test_habitat_token_resolves_from_db_before_env(workspace: Paths, monkeypatch) -> None:
    """A GitHub token saved in the company DB beats habitat.token_env."""
    from ai_organism.agent.repo_tools import (
        GITHUB_TOKEN_PROVIDER, _token, habitat_config_dict,
    )
    from ai_organism.config import CompanyConfig
    from ai_organism.llm.settings import save_provider_key

    import yaml
    data = yaml.safe_load(workspace.company_yaml.read_text(encoding="utf-8")) or {}
    data["habitat"] = {"enabled": True, "remote": "https://github.com/o/r.git"}
    workspace.company_yaml.write_text(yaml.safe_dump(data), encoding="utf-8")
    cfg = CompanyConfig.load(workspace.company_yaml)

    monkeypatch.setenv("GITHUB_TOKEN", "env-token")
    hc = habitat_config_dict(cfg, workspace.db_path)
    assert _token(hc) == "env-token"  # nothing saved yet → env fallback

    save_provider_key(workspace.db_path, provider=GITHUB_TOKEN_PROVIDER,
                      api_key="db-token")
    hc = habitat_config_dict(cfg, workspace.db_path)
    assert _token(hc) == "db-token"  # saved token wins
    # Without a db_path (legacy callers) the env var still works.
    assert _token(habitat_config_dict(cfg)) == "env-token"


def test_save_audits_without_leaking_key(workspace: Paths) -> None:
    from ai_organism.db import connect
    save_llm_settings(workspace.db_path, provider="openai", api_key="topsecret")
    with connect(workspace.db_path) as c:
        rows = c.execute(
            "SELECT detail FROM audit_log WHERE event='llm.settings.updated'"
        ).fetchall()
    assert rows
    assert all("topsecret" not in (r["detail"] or "") for r in rows)


# -------------------- resolution precedence --------------------

def test_resolve_prefers_settings_over_env(workspace: Paths, monkeypatch) -> None:
    monkeypatch.setenv("AI_ORGANISM_BACKEND", "openai")
    save_llm_settings(workspace.db_path, provider="mock")
    r = resolve_backend(workspace.db_path, default_backend="openai")
    assert r.provider.id == "mock"
    assert r.source == "settings"


def test_resolve_falls_back_to_env_then_default(workspace: Paths, monkeypatch) -> None:
    monkeypatch.setenv("AI_ORGANISM_BACKEND", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "env-key")
    r = resolve_backend(workspace.db_path, default_backend="mock")
    assert r.provider.id == "gemini"
    assert r.source == "env"
    assert r.api_key == "env-key"  # key pulled from provider's key_env

    monkeypatch.delenv("AI_ORGANISM_BACKEND", raising=False)
    r2 = resolve_backend(workspace.db_path, default_backend="mock")
    assert r2.provider.id == "mock"
    assert r2.source == "default"


# -------------------- backend construction --------------------

def test_build_openai_compatible_backend_uses_provider_base() -> None:
    r = resolve_provider("gemini")
    be = build_backend_from_resolved(r)
    assert be.name == "gemini"
    assert be.base_url == get_provider("gemini").base_url.rstrip("/")
    assert be.model == get_provider("gemini").default_model


def test_build_gateway_dispatches_new_providers(monkeypatch) -> None:
    monkeypatch.setenv("DASHSCOPE_API_KEY", "x")
    gw = build_gateway("qwen")
    assert gw.backend_name == "qwen"
    # Anthropic requires a key; provide one via env so construction succeeds.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    gw2 = build_gateway("anthropic")
    assert gw2.backend_name == "anthropic"


# -------------------- hot reload --------------------

def test_gateway_hot_reloads_backend_on_settings_change(workspace: Paths) -> None:
    save_llm_settings(workspace.db_path, provider="mock")
    gw = build_gateway(None, db_path=workspace.db_path, default_backend="mock")
    assert gw.backend_name == "mock"

    # Prime the change detector (first call records current mtime).
    gw._maybe_reload_backend()
    assert gw.backend_name == "mock"

    # Founder switches provider in the dashboard.
    save_llm_settings(workspace.db_path, provider="local")  # no key needed
    gw._maybe_reload_backend()
    assert gw.backend_name == "local"


def test_gateway_keeps_backend_when_new_config_is_invalid(workspace: Paths, monkeypatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    save_llm_settings(workspace.db_path, provider="mock")
    gw = build_gateway(None, db_path=workspace.db_path, default_backend="mock")
    gw._maybe_reload_backend()
    # Anthropic with no key fails to build → keep the working mock backend.
    save_llm_settings(workspace.db_path, provider="anthropic", api_key="")
    gw._maybe_reload_backend()
    assert gw.backend_name == "mock"


# -------------------- dashboard Settings page --------------------

def test_settings_page_lists_providers(workspace: Paths) -> None:
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    client = fastapi.TestClient(build_app(workspace), raise_server_exceptions=False)
    r = client.get("/settings")
    assert r.status_code == 200
    body = r.text
    for label in ("Anthropic", "OpenAI", "Gemini", "Kimi", "GLM", "Qwen"):
        assert label in body


def test_settings_post_saves_and_masks_key(workspace: Paths) -> None:
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    client = fastapi.TestClient(build_app(workspace), raise_server_exceptions=False)
    r = client.post("/control/llm", data={
        "provider": "openai", "model": "gpt-4o", "base_url": "", "api_key": "sk-secret",
    }, follow_redirects=False)
    assert r.status_code in (302, 303)
    s = load_llm_settings(workspace.db_path)
    assert s.provider == "openai" and s.model == "gpt-4o" and s.api_key == "sk-secret"
    # The rendered page must never echo the raw key.
    page = client.get("/settings").text
    assert "sk-secret" not in page


def test_settings_post_unknown_provider_rejected(workspace: Paths) -> None:
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    client = fastapi.TestClient(build_app(workspace), raise_server_exceptions=False)
    r = client.post("/control/llm", data={"provider": "bogus"}, follow_redirects=False)
    assert r.status_code == 400


def test_test_connection_succeeds_with_mock(workspace: Paths) -> None:
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    save_llm_settings(workspace.db_path, provider="mock")
    client = fastapi.TestClient(build_app(workspace), raise_server_exceptions=False)
    r = client.post("/control/llm/test")
    assert r.status_code == 200
    assert "Success" in r.text

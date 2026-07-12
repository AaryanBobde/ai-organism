"""The /welcome guided setup and the "no provider configured" state."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.config import load_role_templates
from ai_organism.control import ControlState
from ai_organism.db import connect, init_db
from ai_organism.org import OrgRegistry
from ai_organism.storage.paths import Paths


@pytest.fixture()
def workspace(tmp_path: Path, monkeypatch) -> Paths:
    monkeypatch.delenv("AI_ORGANISM_BACKEND", raising=False)
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    seed_default_org(p, OrgRegistry(p.db_path), load_role_templates(p.roles_dir))
    return p


@pytest.fixture()
def unseeded_workspace(tmp_path: Path, monkeypatch) -> Paths:
    """A company exactly as `ai-organism init` leaves it: no agents yet."""
    monkeypatch.delenv("AI_ORGANISM_BACKEND", raising=False)
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _client(ws: Paths):
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from ai_organism.web.app import build_app
    return TestClient(build_app(ws), raise_server_exceptions=True)


# ---------------------------------------------------------------------------
# Unconfigured provider state
# ---------------------------------------------------------------------------


def test_resolve_backend_unconfigured(workspace: Paths) -> None:
    from ai_organism.llm.settings import resolve_backend
    r = resolve_backend(workspace.db_path, default_backend="")
    assert r.provider.id == ""
    assert r.provider.kind == "none"


async def test_unconfigured_backend_fails_with_guidance(workspace: Paths) -> None:
    from ai_organism.llm.gateway import (LLMRequest,
                                         build_backend_from_resolved)
    from ai_organism.llm.settings import resolve_backend
    backend = build_backend_from_resolved(
        resolve_backend(workspace.db_path, default_backend=""))
    assert backend.name == "unconfigured"
    with pytest.raises(RuntimeError, match="No AI provider is configured"):
        await backend.complete(LLMRequest(system="s", messages=[]))


def test_settings_page_renders_unconfigured(workspace: Paths) -> None:
    client = _client(workspace)
    page = client.get("/settings").text
    assert "No AI provider connected yet" in page
    assert "Not configured" in page


def test_llm_test_endpoint_fails_cleanly_when_unconfigured(workspace: Paths) -> None:
    client = _client(workspace)
    r = client.post("/control/llm/test")
    assert r.status_code == 200
    assert "Failed" in r.text
    assert "No AI provider is configured" in r.text


def test_product_registry_ships_no_mock_provider(workspace: Paths) -> None:
    # The suite itself registers "mock" (conftest), so ask a clean interpreter.
    code = ("from ai_organism.llm.providers import PROVIDERS; "
            "import sys; sys.exit(1 if 'mock' in PROVIDERS else 0)")
    proc = subprocess.run([sys.executable, "-c", code],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_gemini_defaults_are_current_free_tier_models() -> None:
    """Free-tier keys stop working against retired flash models; the default
    must track a STABLE model the free tier serves generously (regressions:
    the old gemini-2.0-flash default made every valid-key connection test
    429; gemini-3-flash-preview gets only ~20 free requests/day, so the org
    stalled with silent 429s minutes after launch)."""
    from ai_organism.llm.providers import get_provider
    g = get_provider("gemini")
    assert g is not None
    assert g.default_model == "gemini-2.5-flash"
    assert "preview" not in g.default_model  # previews have ~20 req/day free
    assert "gemini-2.0-flash" not in (g.suggested_models or [])
    assert "gemini-2.5-flash-lite" not in (g.suggested_models or [])  # 404 for new users


# ---------------------------------------------------------------------------
# The /welcome wizard (3 steps: Brain -> Habitat -> Launch)
# ---------------------------------------------------------------------------


def test_welcome_renders_every_step(workspace: Paths) -> None:
    client = _client(workspace)
    for step, marker in [(1, "Connect a brain"),
                         (2, "Give it a repository"),
                         (3, "Launch the company")]:
        page = client.get(f"/welcome?step={step}")
        assert page.status_code == 200
        assert marker in page.text, f"step {step} missing {marker!r}"


def test_welcome_step1_is_gemini_first(workspace: Paths) -> None:
    page = _client(workspace).get("/welcome?step=1").text
    assert "https://aistudio.google.com/app/apikey" in page
    assert "gemini-2.5-flash" in page
    assert "free" in page.lower()
    # Other providers are one link away, not a wall of choices.
    assert "/settings#provider" in page


def test_welcome_llm_saves_and_live_tests(workspace: Paths) -> None:
    client = _client(workspace)
    r = client.post("/welcome/llm", data={"provider": "mock"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert "step=2" in r.headers["location"] and "ok=llm" in r.headers["location"]
    from ai_organism.llm.settings import load_llm_settings
    saved = load_llm_settings(workspace.db_path)
    assert saved is not None and saved.provider == "mock"


def test_welcome_llm_defaults_to_gemini(workspace: Paths) -> None:
    """The slim form posts only the key; the provider falls back to Gemini."""
    client = _client(workspace)
    client.post("/welcome/llm", data={"api_key": "AIza-not-a-real-key"},
                follow_redirects=False)
    from ai_organism.llm.settings import load_llm_settings
    saved = load_llm_settings(workspace.db_path)
    assert saved is not None and saved.provider == "gemini"


def test_welcome_llm_error_does_not_double_message(workspace: Paths) -> None:
    """A failed test shows the error only — never error + 'connected'."""
    client = _client(workspace)
    r = client.post("/welcome/llm", data={"api_key": "AIza-not-a-real-key"},
                    follow_redirects=True)
    page = r.text
    assert "That didn't work" in page
    assert "Continue →" not in page  # no simultaneous success affordance


def test_welcome_habitat_saves_with_safe_defaults(workspace: Paths, tmp_path: Path) -> None:
    client = _client(workspace)
    local_repo = tmp_path / "sandbox-repo"
    r = client.post("/welcome/habitat", data={"remote": str(local_repo)},
                    follow_redirects=False)
    assert r.status_code == 303 and "step=3" in r.headers["location"]
    import yaml
    hab = (yaml.safe_load(workspace.company_yaml.read_text(encoding="utf-8"))
           or {}).get("habitat") or {}
    assert hab["enabled"] is True
    assert hab["remote"] == str(local_repo)
    assert hab["allow_push"] is True and hab["allow_merge"] is False


def test_welcome_launch_names_sends_and_finishes(workspace: Paths) -> None:
    client = _client(workspace)
    r = client.post("/welcome/launch",
                    data={"name": "Sundial Labs",
                          "body": "Plan a PDF summarizer."},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    from ai_organism.config import CompanyConfig
    assert CompanyConfig.load(workspace.company_yaml).name == "Sundial Labs"
    with connect(workspace.db_path) as c:
        n = c.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE kind='directive'"
        ).fetchone()["n"]
    assert n == 1
    assert ControlState(workspace.db_path).get("onboarding") == "done"


def test_welcome_launch_auto_seeds_the_org(unseeded_workspace: Paths) -> None:
    """A company straight from `init` has no agents; launching hires them."""
    client = _client(unseeded_workspace)
    r = client.post("/welcome/launch", data={"body": "First goal."},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    reg = OrgRegistry(unseeded_workspace.db_path)
    assert len(reg.all_active()) > 0
    with connect(unseeded_workspace.db_path) as c:
        n = c.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE kind='directive'"
        ).fetchone()["n"]
    assert n == 1


def test_control_directive_auto_seeds_too(unseeded_workspace: Paths) -> None:
    client = _client(unseeded_workspace)
    r = client.post("/control/directive", data={"body": "Go."},
                    follow_redirects=False)
    assert r.status_code == 303  # no more "no active agents" 400
    assert len(OrgRegistry(unseeded_workspace.db_path).all_active()) > 0


def test_welcome_done_marks_state_and_stops_redirect(workspace: Paths) -> None:
    client = _client(workspace)
    r = client.post("/welcome/done", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert ControlState(workspace.db_path).get("onboarding") == "done"
    assert client.get("/", follow_redirects=False).status_code == 200


def test_rail_shows_setup_guide_until_provider_saved(workspace: Paths) -> None:
    client = _client(workspace)
    ControlState(workspace.db_path).set("onboarding", "started")
    assert "Setup guide" in client.get("/org").text
    from ai_organism.llm.settings import save_llm_settings
    save_llm_settings(workspace.db_path, provider="mock")
    assert "Setup guide" not in client.get("/org").text

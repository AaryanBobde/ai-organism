"""Tests for the six release-hardening improvements:

1. Secure API key storage (keyring + perms)
2. AI_ORGANISM_ROOT honored by the CLI
3. Per-call retry/backoff on transient LLM errors
4. Live model listing across provider kinds
5. Provider + token spend on the Overview page
6. Dashboard Start/Stop scheduler control
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from ai_organism.bootstrap import write_defaults
from ai_organism.db import init_db
from ai_organism.storage.paths import Paths


@pytest.fixture()
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _patch_transport(monkeypatch, module: str, handler):
    real_cls = httpx.AsyncClient

    class _Patched(real_cls):  # type: ignore[misc]
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(f"{module}.httpx.AsyncClient", _Patched)


# -------------------- #2 CLI root --------------------

def test_cli_paths_honor_ai_organism_root(monkeypatch, tmp_path: Path) -> None:
    from ai_organism import cli
    monkeypatch.setenv("AI_ORGANISM_ROOT", str(tmp_path))
    p = cli._paths()
    assert p.root == tmp_path


# -------------------- #1 secure key storage --------------------

class _FakeKeyring:
    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def set_password(self, service, user, password):
        self.store[(service, user)] = password

    def get_password(self, service, user):
        return self.store.get((service, user))

    def delete_password(self, service, user):
        self.store.pop((service, user), None)


def test_key_stored_in_local_db_when_no_keyring(workspace: Paths, monkeypatch) -> None:
    from ai_organism.llm import settings as S
    monkeypatch.setattr(S, "_keyring", lambda: None)
    S.save_llm_settings(workspace.db_path, provider="openai", api_key="sk-local")
    s = S.load_llm_settings(workspace.db_path)
    assert s.api_key == "sk-local"
    assert s.key_location == "local"


def test_key_stored_in_keyring_when_available(workspace: Paths, monkeypatch) -> None:
    from ai_organism.db import connect
    from ai_organism.llm import settings as S
    fake = _FakeKeyring()
    monkeypatch.setattr(S, "_keyring", lambda: fake)
    S.save_llm_settings(workspace.db_path, provider="openai", api_key="sk-secret")
    # DB must hold only the sentinel, never the secret.
    with connect(workspace.db_path) as c:
        raw = c.execute("SELECT api_key FROM llm_settings WHERE id=1").fetchone()["api_key"]
    assert raw == S._KEYRING_SENTINEL
    assert "sk-secret" not in raw
    # ...but load transparently resolves it from the keyring.
    s = S.load_llm_settings(workspace.db_path)
    assert s.api_key == "sk-secret"
    assert s.key_location == "keyring"


def test_keyring_preserved_when_key_omitted(workspace: Paths, monkeypatch) -> None:
    from ai_organism.llm import settings as S
    fake = _FakeKeyring()
    monkeypatch.setattr(S, "_keyring", lambda: fake)
    S.save_llm_settings(workspace.db_path, provider="openai", api_key="sk-keep")
    S.save_llm_settings(workspace.db_path, provider="openai", model="gpt-4o", api_key=None)
    s = S.load_llm_settings(workspace.db_path)
    assert s.api_key == "sk-keep" and s.model == "gpt-4o"


# -------------------- #3 retry/backoff --------------------

async def test_openai_backend_retries_transient_503(monkeypatch) -> None:
    monkeypatch.setenv("AI_ORGANISM_LLM_RETRY_BASE_DELAY", "0")  # no real sleeping
    monkeypatch.setenv("AI_ORGANISM_LLM_RETRIES", "3")
    from ai_organism.llm.openai_backend import OpenAIBackend
    from ai_organism.llm.gateway import LLMRequest

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(503, text="overloaded")
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        })

    _patch_transport(monkeypatch, "ai_organism.llm.openai_backend", handler)
    be = OpenAIBackend(api_key="k", base_url="https://example.test/v1", model="m")
    resp = await be.complete(LLMRequest(system="s", messages=[{"role": "user", "content": "u"}]))
    assert resp.text == "ok"
    assert calls["n"] == 3  # two 503s then success


async def test_retry_gives_up_and_raises_on_persistent_5xx(monkeypatch) -> None:
    monkeypatch.setenv("AI_ORGANISM_LLM_RETRY_BASE_DELAY", "0")
    monkeypatch.setenv("AI_ORGANISM_LLM_RETRIES", "1")
    from ai_organism.llm.openai_backend import OpenAIBackend
    from ai_organism.llm.gateway import LLMRequest

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    _patch_transport(monkeypatch, "ai_organism.llm.openai_backend", handler)
    be = OpenAIBackend(api_key="k", base_url="https://example.test/v1", model="m")
    with pytest.raises(httpx.HTTPStatusError):
        await be.complete(LLMRequest(system="s", messages=[{"role": "user", "content": "u"}]))


async def test_4xx_is_not_retried(monkeypatch) -> None:
    monkeypatch.setenv("AI_ORGANISM_LLM_RETRY_BASE_DELAY", "0")
    monkeypatch.setenv("AI_ORGANISM_LLM_RETRIES", "5")
    from ai_organism.llm.openai_backend import OpenAIBackend
    from ai_organism.llm.gateway import LLMRequest

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, text="bad request")

    _patch_transport(monkeypatch, "ai_organism.llm.openai_backend", handler)
    be = OpenAIBackend(api_key="k", base_url="https://example.test/v1", model="m")
    with pytest.raises(httpx.HTTPStatusError):
        await be.complete(LLMRequest(system="s", messages=[{"role": "user", "content": "u"}]))
    assert calls["n"] == 1  # not retried


# -------------------- #4 model listing --------------------

async def test_list_models_openai_shape(monkeypatch) -> None:
    from ai_organism.llm import models as M
    from ai_organism.llm.settings import resolve_provider

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/models")
        return httpx.Response(200, json={"data": [{"id": "b"}, {"id": "a"}]})

    _patch_transport(monkeypatch, "ai_organism.llm.models", handler)
    out = await M.list_models(resolve_provider("openai"))
    assert out == ["a", "b"]  # sorted


async def test_list_models_ollama_shape(monkeypatch) -> None:
    from ai_organism.llm import models as M
    from ai_organism.llm.settings import resolve_provider

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/api/tags")
        return httpx.Response(200, json={"models": [{"name": "llama3.2"}]})

    _patch_transport(monkeypatch, "ai_organism.llm.models", handler)
    out = await M.list_models(resolve_provider("ollama"))
    assert out == ["llama3.2"]


async def test_list_models_mock_is_static() -> None:
    from ai_organism.llm import models as M
    from ai_organism.llm.settings import resolve_provider
    assert await M.list_models(resolve_provider("mock")) == ["mock"]


def test_models_endpoint_mock_provider(workspace: Paths) -> None:
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    client = fastapi.TestClient(build_app(workspace), raise_server_exceptions=False)
    r = client.post("/control/llm/models", data={"provider": "mock"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] and body["models"] == ["mock"]


# -------------------- #5 overview surfaces provider + spend (#2 live partial) --------------------

def test_overview_status_partial_shows_provider_and_spend(workspace: Paths) -> None:
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    from ai_organism.llm.settings import save_llm_settings
    save_llm_settings(workspace.db_path, provider="mock")
    client = fastapi.TestClient(build_app(workspace), raise_server_exceptions=False)
    # The home page hosts a poller; the live data comes from the partial.
    page = client.get("/").text
    assert "/overview/status.partial" in page
    part = client.get("/overview/status.partial").text
    assert "Mock (test suite)" in part
    assert "token spend" in part.lower()
    assert "worker idle" in part


# -------------------- #3 directive recipient dropdown --------------------

def test_directive_form_uses_agent_dropdown(workspace: Paths) -> None:
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    from ai_organism.config import load_role_templates
    from ai_organism.org import OrgRegistry
    from ai_organism.bootstrap import seed_default_org
    roles = load_role_templates(workspace.roles_dir)
    seed_default_org(workspace, OrgRegistry(workspace.db_path), roles)
    client = fastapi.TestClient(build_app(workspace), raise_server_exceptions=False)
    page = client.get("/").text
    assert "<select" in page and 'name="to"' in page
    assert "CEO (highest-ranked)" in page
    assert "Ada — ceo" in page  # seeded CEO appears by name, not UUID


# -------------------- #6 dashboard run control (worker-scoped) --------------------

def test_start_runs_continuously_and_records_pid(workspace: Paths, monkeypatch) -> None:
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    from ai_organism.control import ControlState

    captured = {}

    class _FakeProc:
        pid = 4242

    import subprocess
    def _fake_popen(args, **k):
        captured["args"] = args
        return _FakeProc()
    monkeypatch.setattr(subprocess, "Popen", _fake_popen)

    client = fastapi.TestClient(build_app(workspace), raise_server_exceptions=False)
    assert "worker idle" in client.get("/overview/status.partial").text

    r = client.post("/control/run/start", follow_redirects=False)
    assert r.status_code in (302, 303)
    ctrl = ControlState(workspace.db_path)
    assert ctrl.get("worker_pid") == "4242"
    assert not ctrl.is_shutdown_requested()  # cleared for the fresh run
    # Runs effectively until stopped (large --turns), not a small fixed batch.
    args = captured["args"]
    turns = int(args[args.index("--turns") + 1])
    assert turns >= 100000


def test_stop_is_worker_scoped_not_global_shutdown(workspace: Paths, monkeypatch) -> None:
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    from ai_organism.control import ControlState

    killed = {}
    import os as _os
    monkeypatch.setattr(_os, "kill", lambda pid, sig: killed.setdefault("pid", pid))

    ctrl = ControlState(workspace.db_path)
    ctrl.set("worker_pid", "5555")
    client = fastapi.TestClient(build_app(workspace), raise_server_exceptions=False)
    r = client.post("/control/run/stop", follow_redirects=False)
    assert r.status_code in (302, 303)
    # Terminated the recorded pid and cleared the record...
    assert killed.get("pid") == 5555
    assert ctrl.get("worker_pid") is None
    # ...without flipping the company-wide shutdown flag.
    assert not ctrl.is_shutdown_requested()


# -------------------- #1 no dashboard sign-in by default --------------------

def test_init_does_not_create_dashboard_token(monkeypatch, tmp_path: Path) -> None:
    from ai_organism import cli
    monkeypatch.setenv("AI_ORGANISM_ROOT", str(tmp_path))
    cli.init()
    assert not (Paths(root=tmp_path).data_dir / ".dashboard_token").exists()


def test_controls_work_without_token_by_default(workspace: Paths) -> None:
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    client = fastapi.TestClient(build_app(workspace), raise_server_exceptions=False)
    # No token file → controls are reachable (303 redirect), not 401.
    assert client.post("/control/pause", follow_redirects=False).status_code in (302, 303)


def test_dashboard_auth_off_ignores_token_file(workspace: Paths) -> None:
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    # Even with a token present, dashboard_auth: off disables enforcement.
    (workspace.data_dir / ".dashboard_token").write_text("tok", encoding="utf-8")
    workspace.company_yaml.write_text(
        workspace.company_yaml.read_text(encoding="utf-8") + '\ndashboard_auth: "off"\n',
        encoding="utf-8",
    )
    client = fastapi.TestClient(build_app(workspace), raise_server_exceptions=False)
    assert client.post("/control/pause", follow_redirects=False).status_code in (302, 303)

"""Tests for the local-LLM backends.

The backends are pure httpx clients, so we patch ``httpx.AsyncClient`` to use
a ``MockTransport`` that returns canned responses. No network, no model.
"""
from __future__ import annotations

import json
import os

import httpx
import pytest

from ai_organism.llm import build_gateway
from ai_organism.llm.gateway import LLMRequest
from ai_organism.llm.local_backend import LocalOpenAIBackend, OllamaBackend


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    # Strip any local/openai/ollama env vars so each test sets exactly what it wants.
    for k in list(os.environ):
        if k.startswith(("AI_ORGANISM_", "OPENAI_", "OLLAMA_", "LOCAL_")):
            monkeypatch.delenv(k, raising=False)
    yield


def _patch_transport(monkeypatch, handler):
    """Replace httpx.AsyncClient so any instantiation uses our MockTransport."""
    real_cls = httpx.AsyncClient

    class _Patched(real_cls):  # type: ignore[misc]
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("ai_organism.llm.local_backend.httpx.AsyncClient", _Patched)


async def test_local_backend_calls_openai_compat_endpoint(monkeypatch):
    monkeypatch.setenv("AI_ORGANISM_LOCAL_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("AI_ORGANISM_LOCAL_MODEL", "llama3.2")

    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content.decode())
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "hello from local"}}],
                "usage": {"prompt_tokens": 9, "completion_tokens": 4},
            },
        )

    _patch_transport(monkeypatch, handler)
    be = LocalOpenAIBackend()
    resp = await be.complete(LLMRequest(system="be brief", messages=[{"role": "user", "content": "hi"}]))

    assert resp.text == "hello from local"
    assert resp.prompt_tokens == 9
    assert resp.output_tokens == 4
    assert seen["url"] == "http://127.0.0.1:11434/v1/chat/completions"
    assert seen["body"]["model"] == "llama3.2"
    assert seen["body"]["stream"] is False
    assert seen["body"]["messages"][0] == {"role": "system", "content": "be brief"}
    # No key configured -> no Authorization header.
    assert seen["auth"] is None


async def test_local_backend_sends_api_key_when_provided(monkeypatch):
    monkeypatch.setenv("AI_ORGANISM_LOCAL_BASE_URL", "http://127.0.0.1:9000/v1")
    monkeypatch.setenv("AI_ORGANISM_LOCAL_API_KEY", "sk-local-xyz")

    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    _patch_transport(monkeypatch, handler)
    resp = await LocalOpenAIBackend().complete(
        LLMRequest(system="s", messages=[{"role": "user", "content": "u"}])
    )
    assert resp.text == "ok"
    assert seen["auth"] == "Bearer sk-local-xyz"


async def test_local_backend_unreachable_gives_actionable_error(monkeypatch):
    monkeypatch.setenv("AI_ORGANISM_LOCAL_BASE_URL", "http://127.0.0.1:1/v1")

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _patch_transport(monkeypatch, handler)
    with pytest.raises(RuntimeError, match="local LLM server unreachable"):
        await LocalOpenAIBackend().complete(
            LLMRequest(system="s", messages=[{"role": "user", "content": "u"}])
        )


async def test_ollama_backend_calls_native_endpoint(monkeypatch):
    monkeypatch.setenv("AI_ORGANISM_OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("AI_ORGANISM_OLLAMA_MODEL", "qwen2.5:3b")

    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content.decode())
        return httpx.Response(
            200,
            json={
                "message": {"role": "assistant", "content": "hi from ollama"},
                "prompt_eval_count": 12,
                "eval_count": 5,
                "done": True,
            },
        )

    _patch_transport(monkeypatch, handler)
    resp = await OllamaBackend().complete(
        LLMRequest(system="s", messages=[{"role": "user", "content": "u"}], temperature=0.2, max_tokens=64)
    )

    assert resp.text == "hi from ollama"
    assert resp.prompt_tokens == 12
    assert resp.output_tokens == 5
    assert seen["url"] == "http://127.0.0.1:11434/api/chat"
    assert seen["body"]["model"] == "qwen2.5:3b"
    assert seen["body"]["stream"] is False
    assert seen["body"]["options"]["temperature"] == 0.2
    assert seen["body"]["options"]["num_predict"] == 64


async def test_ollama_backend_adds_scheme_when_missing(monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "127.0.0.1:11434")
    be = OllamaBackend()
    assert be.base_url == "http://127.0.0.1:11434"


async def test_ollama_backend_missing_model_message(monkeypatch):
    monkeypatch.setenv("AI_ORGANISM_OLLAMA_MODEL", "nonexistent")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "model 'nonexistent' not found"})

    _patch_transport(monkeypatch, handler)
    with pytest.raises(RuntimeError, match="ollama pull nonexistent"):
        await OllamaBackend().complete(
            LLMRequest(system="s", messages=[{"role": "user", "content": "u"}])
        )


def test_build_gateway_dispatches_local_and_ollama(monkeypatch):
    gw = build_gateway("local")
    assert gw.backend_name == "local"
    gw = build_gateway("ollama")
    assert gw.backend_name == "ollama"
    with pytest.raises(ValueError, match="Unknown backend"):
        build_gateway("nope")


def test_openai_backend_no_key_redirects_to_local(monkeypatch):
    # No OPENAI_API_KEY, default base URL -> the error message points to Settings/local.
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    from ai_organism.llm.openai_backend import OpenAIBackend
    with pytest.raises(RuntimeError, match="local"):
        OpenAIBackend()


def test_openai_backend_allows_no_key_with_custom_base(monkeypatch):
    # Pointing OPENAI_BASE_URL at a local server should not require a key
    # (preserving backward-compatibility for users who already configured it).
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:11434/v1")
    from ai_organism.llm.openai_backend import OpenAIBackend
    be = OpenAIBackend()  # must not raise
    assert be.api_key == ""
    assert be.base_url == "http://127.0.0.1:11434/v1"

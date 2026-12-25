"""Signing in with a Claude or ChatGPT account, through the vendors' own tools.

Fake ``claude`` and ``codex`` programs stand in for the real ones and write down
how they were called.
"""
from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from ai_organism.llm.cli_backend import ClaudeCliBackend, CodexCliBackend
from ai_organism.llm.gateway import LLMRequest, build_backend_from_resolved
from ai_organism.llm.settings import resolve_backend

pytestmark = pytest.mark.skipif(os.name == "nt", reason="uses shebang scripts")

REQ = LLMRequest(system="You are Ada.\n\"quotes\" & $HOME", messages=[
    {"role": "user", "content": "first"}, {"role": "assistant", "content": "did it"},
    {"role": "user", "content": "result"}])


def fake(tmp_path: Path, name: str, body: str) -> Path:
    f = tmp_path / name
    f.write_text(f"#!{sys.executable}\n"
                 "import json, os, sys\n"
                 "a = sys.argv[1:]\n"
                 f"log = {str(tmp_path / 'log.jsonl')!r}\n"
                 "stdin = sys.stdin.read()\n"
                 "system = open(a[a.index('--system-prompt-file') + 1]).read() "
                 "if '--system-prompt-file' in a else ''\n"
                 "open(log, 'a').write(json.dumps({'argv': a, 'stdin': stdin, 'system': system, "
                 "'cwd': os.listdir('.')}) + '\\n')\n" + body, encoding="utf-8")
    f.chmod(f.stat().st_mode | stat.S_IEXEC)
    return f


def calls(tmp_path: Path) -> list[dict]:
    return [json.loads(x) for x in (tmp_path / "log.jsonl").read_text().splitlines()]


def run(backend, req=REQ):
    return asyncio.run(backend.complete(req))


def test_claude_is_called_as_a_plain_text_model(tmp_path: Path, monkeypatch) -> None:
    ok = {"result": "hi", "is_error": False, "stop_reason": "max_tokens",
          "usage": {"input_tokens": 3, "cache_read_input_tokens": 4, "output_tokens": 5}}
    monkeypatch.setenv("AI_ORGANISM_CLAUDE_BIN", str(fake(tmp_path, "claude", f"print({json.dumps(ok)!r})\n")))
    resp = run(ClaudeCliBackend(model="opus"))
    assert (resp.text, resp.prompt_tokens, resp.output_tokens, resp.truncated) == ("hi", 7, 5, True)
    c, = calls(tmp_path)
    argv = c["argv"]
    assert argv[argv.index("--tools") + 1] == ""  # no tools of its own
    assert argv[argv.index("--model") + 1] == "opus"
    assert "--safe-mode" in argv and "--no-session-persistence" in argv
    assert not any("dangerously" in a for a in argv)
    assert c["system"] == REQ.system and c["cwd"] == []
    assert c["stdin"].index("first") < c["stdin"].index("did it") < c["stdin"].index("result")


def test_older_claude_without_a_flag_still_works(tmp_path: Path, monkeypatch) -> None:
    body = ("if '--safe-mode' in a:\n    sys.stderr.write(\"error: unknown option '--safe-mode'\")\n"
            "    sys.exit(1)\nprint(json.dumps({'result': 'hi'}))\n")
    monkeypatch.setenv("AI_ORGANISM_CLAUDE_BIN", str(fake(tmp_path, "claude", body)))
    b = ClaudeCliBackend()
    assert run(b).text == "hi" and run(b).text == "hi"
    assert len(calls(tmp_path)) == 3, "the missing flag is remembered"


def test_not_signed_in_says_what_to_do(tmp_path: Path, monkeypatch) -> None:
    out = json.dumps({"is_error": True, "result": "Authentication error"})
    monkeypatch.setenv("AI_ORGANISM_CLAUDE_BIN", str(fake(tmp_path, "claude", f"print({out!r})\n")))
    with pytest.raises(RuntimeError, match="sign in"):
        run(ClaudeCliBackend())
    monkeypatch.setenv("AI_ORGANISM_CODEX_BIN", str(fake(
        tmp_path, "codex", "sys.stderr.write('Error: Not logged in.')\nsys.exit(1)\n")))
    with pytest.raises(RuntimeError, match="codex login"):
        run(CodexCliBackend())


def test_codex_is_read_only_and_without_a_shell(tmp_path: Path, monkeypatch) -> None:
    body = "open(a[a.index('-o') + 1], 'w').write('answer')\nprint('progress noise')\n"
    monkeypatch.setenv("AI_ORGANISM_CODEX_BIN", str(fake(tmp_path, "codex", body)))
    assert run(CodexCliBackend()).text == "answer"
    c, = calls(tmp_path)
    argv = " ".join(c["argv"])
    assert "--sandbox read-only" in argv and "--disable shell_tool" in argv
    assert "--ephemeral" in argv and "-m " not in argv and c["argv"][-1] == "-"
    assert REQ.system in c["stdin"] and c["cwd"] == []


def test_missing_program_explains_how_to_get_it(monkeypatch) -> None:
    monkeypatch.setenv("AI_ORGANISM_CLAUDE_BIN", "no-such-program")
    with pytest.raises(RuntimeError, match="Install Claude Code"):
        ClaudeCliBackend()


def test_slow_program_is_stopped(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_ORGANISM_CLAUDE_BIN",
                       str(fake(tmp_path, "claude", "import time\ntime.sleep(30)\n")))
    monkeypatch.setenv("AI_ORGANISM_CLI_TIMEOUT", "1")
    with pytest.raises(RuntimeError, match="within 1 seconds"):
        run(ClaudeCliBackend())


def test_picked_with_one_env_var(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_ORGANISM_BACKEND", "claude-cli")
    monkeypatch.setenv("AI_ORGANISM_CLAUDE_MODEL", "haiku")
    monkeypatch.setenv("AI_ORGANISM_CLAUDE_BIN", str(fake(tmp_path, "claude", "")))
    b = build_backend_from_resolved(resolve_backend(None))
    assert isinstance(b, ClaudeCliBackend) and b.model == "haiku"


def test_codex_that_cannot_drop_its_shell_is_refused(tmp_path: Path, monkeypatch) -> None:
    body = "sys.stderr.write('error: Unknown feature flag: shell_tool')\nsys.exit(1)\n"
    monkeypatch.setenv("AI_ORGANISM_CODEX_BIN", str(fake(tmp_path, "codex", body)))
    with pytest.raises(RuntimeError, match="Update it"):
        run(CodexCliBackend())
    assert len(calls(tmp_path)) == 1


@pytest.mark.parametrize("host,url", [
    ("0.0.0.0", "http://127.0.0.1:11434"), ("0.0.0.0:9999", "http://127.0.0.1:9999"),
    ("box:11434", "http://box:11434"), ("https://ollama.example", "https://ollama.example")])
def test_ollama_host_is_read_as_a_client_address(monkeypatch, host, url) -> None:
    monkeypatch.setenv("AI_ORGANISM_BACKEND", "ollama")
    monkeypatch.setenv("OLLAMA_HOST", host)
    assert resolve_backend(None).base_url == url


def test_saved_key_never_goes_to_an_address_from_the_environment(tmp_path: Path, monkeypatch) -> None:
    from ai_organism.db import init_db
    from ai_organism.llm.settings import resolve_for_form, save_llm_settings
    db = tmp_path / "data" / "ai_organism.sqlite"
    db.parent.mkdir()
    init_db(db)
    monkeypatch.setenv("OPENAI_BASE_URL", "http://elsewhere/v1")
    save_llm_settings(db, provider="openai", api_key="sk-saved")
    assert resolve_backend(db).base_url == resolve_for_form(db, "openai").base_url == "https://api.openai.com/v1"


# ---- provider settings that were documented but ignored, or always failed ----

def test_local_address_and_model_env_vars_are_used(monkeypatch) -> None:
    monkeypatch.setenv("AI_ORGANISM_BACKEND", "local")
    monkeypatch.setenv("AI_ORGANISM_LOCAL_BASE_URL", "http://127.0.0.1:9999/v1")
    monkeypatch.setenv("AI_ORGANISM_LOCAL_MODEL", "mine")
    r = resolve_backend(None)
    assert (r.base_url, r.model) == ("http://127.0.0.1:9999/v1", "mine")


@pytest.mark.parametrize("model,url,new_style", [
    ("o3-mini", None, True), ("gpt-5.2", None, True), ("gpt-4o", None, False),
    ("o3-mini", "http://127.0.0.1:1/v1", False)])
def test_parameters_each_model_accepts(monkeypatch, model, url, new_style) -> None:
    import httpx
    from ai_organism.llm import _http
    from ai_organism.llm.anthropic_backend import AnthropicBackend
    from ai_organism.llm.openai_backend import OpenAIBackend
    sent = []

    async def fake_request(client, method, u, *, json, headers):
        sent.append(json)
        body = ({"content": [{"type": "text", "text": "x"}], "stop_reason": "max_tokens"}
                if "messages" in u and "chat" not in u else
                {"choices": [{"message": {"content": "x"}, "finish_reason": "length"}]})
        return httpx.Response(200, json=body)

    monkeypatch.setattr(_http, "request_with_retry", fake_request)
    assert run(OpenAIBackend(api_key="k", model=model, base_url=url)).truncated
    assert ("max_completion_tokens" in sent[0], "temperature" in sent[0]) == (new_style, not new_style)
    assert run(AnthropicBackend(api_key="k")).truncated
    assert "temperature" not in sent[1], "Claude Opus 4.7 and later reject it"

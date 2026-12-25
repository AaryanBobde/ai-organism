"""Use a Claude or ChatGPT account instead of an API key.

This runs the vendor's own command-line tool (``claude`` or ``codex``) that you
installed and signed in to yourself, once per model call. The app never shows a
login page, never sees your password or token, and does not read the files the
tools keep them in. That is deliberate: Anthropic does not allow other apps to
offer Claude login or to handle its credentials, but you may sign in to the
unmodified Claude Code program with your own plan.

It is meant for one person running their own company on their own machine. Calls
count against your plan's limits. If you run companies for other people, use API
keys; the playground refuses these providers.

The tools are full coding agents, so each call switches that off: no tools (or,
for Codex, no shell and a read-only sandbox), none of your personal instructions
or plugins, and an empty temporary folder as the working directory. The agents
of this company act only through the company's own tools and approvals.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from pathlib import Path

from .gateway import LLMRequest, LLMResponse

_TIMEOUT_S = 600.0


def _find(env_name: str, default: str) -> str | None:
    want = os.environ.get(env_name, "").strip() or default
    return shutil.which(want)


def _transcript(messages: list[dict[str, str]]) -> str:
    """The tools take one prompt, so an ongoing turn is written out in full."""
    if len(messages) == 1:
        return messages[0]["content"]
    parts = ["This is your turn so far. Write your next reply, and only that."]
    for m in messages:
        who = "you replied" if m["role"] == "assistant" else "message to you"
        parts.append(f"=== {who} ===\n{m['content']}")
    parts.append("=== your next reply ===")
    return "\n\n".join(parts)


class _CliBackend:
    name = "cli"
    bin_env = ""
    program = ""
    install_hint = ""
    # Flags that only make the call more isolated. Dropped, one at a time, when
    # an older version of the tool does not know them.
    optional: list[list[str]] = []

    def __init__(self, *, model: str | None = None) -> None:
        self.model = (model or "").strip()
        found = _find(self.bin_env, self.program)
        if found is None:
            raise RuntimeError(f"The `{self.program}` command was not found. {self.install_hint}")
        self.binary = found
        self._optional = [list(x) for x in self.optional]
        try:
            self.timeout = float(os.environ.get("AI_ORGANISM_CLI_TIMEOUT", _TIMEOUT_S))
        except ValueError:
            self.timeout = _TIMEOUT_S

    # Subclasses: build the command and prompt, read the answer.
    def _command(self, req: LLMRequest, tmp: Path) -> tuple[list[str], str]:
        raise NotImplementedError

    def _parse(self, out: str, err: str, code: int, tmp: Path) -> LLMResponse:
        raise NotImplementedError

    async def complete(self, req: LLMRequest) -> LLMResponse:
        with tempfile.TemporaryDirectory(prefix="ai-organism-") as d:
            tmp = Path(d)
            (tmp / "empty").mkdir()
            while True:
                argv, prompt = self._command(req, tmp)
                out, err, code = await self._run(argv, prompt, tmp / "empty")
                unknown = self._unknown_option(err) if code else None
                if unknown is None:
                    break
                self._optional.remove(unknown)
            resp = self._parse(out, err, code, tmp)
        if not resp.prompt_tokens:
            resp.prompt_tokens = (len(req.system) + len(prompt)) // 4
        if not resp.output_tokens:
            resp.output_tokens = len(resp.text) // 4
        return resp

    def _unknown_option(self, err: str) -> list[str] | None:
        low = err.lower()
        if not any(s in low for s in ("unknown option", "unexpected argument", "unknown feature")):
            return None
        return next((o for o in self._optional
                     if o[-1].lower() in low), None)

    async def _run(self, argv: list[str], prompt: str, cwd: Path) -> tuple[str, str, int]:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(cwd),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(prompt.encode("utf-8")), timeout=self.timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError) as e:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
            if isinstance(e, asyncio.CancelledError):
                raise
            raise RuntimeError(
                f"`{self.program}` gave no answer within {self.timeout:.0f} seconds") from e
        return (out.decode("utf-8", errors="replace"),
                err.decode("utf-8", errors="replace"), proc.returncode or 0)


class ClaudeCliBackend(_CliBackend):
    """``claude -p`` (Claude Code), signed in by the user."""
    name = "claude-cli"
    bin_env = "AI_ORGANISM_CLAUDE_BIN"
    program = "claude"
    install_hint = ("Install Claude Code (https://code.claude.com/docs), run `claude` "
                    "once in a terminal and sign in.")
    optional = [["--safe-mode"], ["--strict-mcp-config"], ["--no-session-persistence"]]

    def _command(self, req: LLMRequest, tmp: Path) -> tuple[list[str], str]:
        sys_file = tmp / "system.txt"
        sys_file.write_text(req.system or "Answer the message.", encoding="utf-8")
        argv = [self.binary, "-p", "--output-format", "json", "--tools", "",
                "--system-prompt-file", str(sys_file)]
        argv += [x for opt in self._optional for x in opt]
        if self.model:
            argv += ["--model", self.model]
        return argv, _transcript(req.messages)

    def _parse(self, out: str, err: str, code: int, tmp: Path) -> LLMResponse:
        data = None
        for line in [out.strip(), *reversed(out.strip().splitlines())]:
            try:
                data = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
        if isinstance(data, list):  # verbose output lists every event
            data = next((d for d in reversed(data)
                         if isinstance(d, dict) and d.get("type") == "result"), None)
        if not isinstance(data, dict):
            raise RuntimeError(f"`claude` failed (exit {code}): {(err or out).strip()[:400]}")
        text = str(data.get("result") or "")
        if data.get("is_error") or code:
            hint = ""
            if any(s in text.lower() for s in ("auth", "log in", "login", "signed in")):
                hint = " Run `claude` in a terminal on this machine and sign in, then try again."
            why = (text or err).strip()[:400].rstrip(".")
            raise RuntimeError(f"`claude` could not answer: {why}.{hint}")
        u = data.get("usage") or {}
        return LLMResponse(
            text=text,
            prompt_tokens=sum(int(u.get(k) or 0) for k in (
                "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")),
            output_tokens=int(u.get("output_tokens") or 0),
            truncated=data.get("stop_reason") == "max_tokens",
            raw=data,
        )


class CodexCliBackend(_CliBackend):
    """``codex exec`` (OpenAI Codex), signed in with a ChatGPT account."""
    name = "codex-cli"
    bin_env = "AI_ORGANISM_CODEX_BIN"
    program = "codex"
    install_hint = ("Install it with `npm i -g @openai/codex`, then run `codex login` "
                    "and choose Sign in with ChatGPT.")
    optional = [["--ephemeral"], ["--ignore-user-config"], ["--ignore-rules"],
                ["--disable", "unified_exec"]]

    def _command(self, req: LLMRequest, tmp: Path) -> tuple[list[str], str]:
        argv = [self.binary, "exec", "--skip-git-repo-check", "--sandbox", "read-only",
                "--color", "never", "-o", str(tmp / "answer.txt"),
                # Not optional: with a shell, Codex could read files on this
                # machine because a web page told an agent to ask for them.
                "--disable", "shell_tool"]
        argv += [x for opt in self._optional for x in opt]
        if self.model:
            argv += ["-m", self.model]
        prompt = (
            "You are answering as a character in another program. Reply with text only: "
            "do not run commands, open files or use any tool of your own. Where the "
            "instructions below describe <tool_call> blocks, write those blocks as text; "
            "the other program runs them.\n\n"
            f"=== instructions ===\n{req.system}\n\n{_transcript(req.messages)}")
        return [*argv, "-"], prompt

    def _parse(self, out: str, err: str, code: int, tmp: Path) -> LLMResponse:
        answer = tmp / "answer.txt"
        text = answer.read_text(encoding="utf-8", errors="replace") if answer.exists() else out
        if code or not text.strip():
            msg = (err or out).strip()
            if "shell_tool" in msg:
                raise RuntimeError("This version of `codex` cannot turn its own shell off. "
                                   "Update it: npm i -g @openai/codex@latest")
            hint = " Run `codex login` in a terminal, then try again." if "log" in msg.lower() else ""
            raise RuntimeError(f"`codex` could not answer (exit {code}): {msg[-400:]}{hint}")
        return LLMResponse(text=text.strip("\n"))


BACKENDS = {"claude-cli": ClaudeCliBackend, "codex-cli": CodexCliBackend}


def build_cli_backend(provider_id: str, model: str | None) -> _CliBackend:
    return BACKENDS[provider_id](model=model)

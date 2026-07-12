"""Tool registry + capability gating.

Tool calls in agent output use a simple bracketed syntax:

    <tool_call>name.path arg1="value" arg2="value with \\"escapes\\""</tool_call>

Multiple tool calls per turn are allowed and processed in order.
"""
from __future__ import annotations

import fnmatch
import re
import shlex
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

ToolFn = Callable[["ToolContext", dict[str, str]], Awaitable["ToolResult"]]


@dataclass
class ToolResult:
    ok: bool
    output: str


@dataclass
class Tool:
    name: str
    fn: ToolFn
    description: str = ""
    # HITL gate. When True, the runtime parks calls to this tool in
    # `tool_approvals` (status=pending) and a human (or upstream founder
    # agent) must approve before re-execution. Default False runs the tool
    # inline.
    requires_approval: bool = False
    # Async jobs. When True, the runtime honours an
    # ``args.background == True`` flag by enqueueing the call into the
    # `jobs` table instead of running it inline. The agent receives
    # {"job_id": <n>} and must poll via ``jobs.poll``. When False (default)
    # the flag is ignored.
    supports_background: bool = False


class ToolContext:
    """Bundle of per-turn services handed to tool functions."""

    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def visible_to(self, allowed_globs: list[str]) -> list[Tool]:
        out = []
        for t in self._tools.values():
            if any(fnmatch.fnmatch(t.name, g) for g in allowed_globs):
                out.append(t)
        return out

    def is_allowed(self, name: str, allowed_globs: list[str]) -> bool:
        return any(fnmatch.fnmatch(name, g) for g in allowed_globs)


# Accept <tool_code> as an alias of <tool_call>: Gemini models are trained on
# that spelling and emit it no matter what the prompt says. Before the alias,
# such calls were silently DROPPED — the agent believed it had acted (memory
# writes, messages) while nothing ran — and the raw block leaked into the
# turn summary shown on the dashboard. The backreference keeps pairs matched
# (<tool_call>…</tool_code> is not a call).
_TOOL_RE = re.compile(r"<tool_(call|code)>\s*(.*?)\s*</tool_\1>", re.DOTALL)
# A reply truncated by max_tokens can end with an unclosed block; never show
# that half-call as prose.
_TOOL_TRAIL_RE = re.compile(r"<tool_(?:call|code)>(?:(?!</tool_).)*$", re.DOTALL)
_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_UNTRUSTED_RE = re.compile(r"<untrusted\b[^>]*>.*?</untrusted>", re.DOTALL | re.IGNORECASE)


def _scrub_unsafe_blocks(text: str) -> str:
    """Replace fenced code blocks and <untrusted>...</untrusted> spans with
    blank space of equal length, so positions are preserved but any
    ``<tool_call>`` tokens inside them are no longer matched.

    This guards against prompt-injection / re-execution: an LLM that
    quotes another agent's prior tool-call (or a doc that contains the
    tool-call DSL inside a ``` fence) will not have those calls executed.
    """
    def _blank(match: re.Match[str]) -> str:
        return " " * len(match.group(0))
    text = _FENCE_RE.sub(_blank, text)
    text = _UNTRUSTED_RE.sub(_blank, text)
    return text


def parse_tool_calls(text: str) -> list[tuple[str, dict[str, str]]]:
    safe = _scrub_unsafe_blocks(text)
    calls: list[tuple[str, dict[str, str]]] = []
    for m in _TOOL_RE.finditer(safe):
        body = m.group(2).strip()
        if not body:
            continue
        try:
            tokens = shlex.split(body, posix=True)
        except ValueError:
            continue
        if not tokens:
            continue
        name = tokens[0]
        kwargs: dict[str, str] = {}
        for tok in tokens[1:]:
            if "=" in tok:
                k, _, v = tok.partition("=")
                kwargs[k.strip()] = v
            else:
                kwargs.setdefault("_pos", "")
                kwargs["_pos"] += (" " + tok if kwargs["_pos"] else tok)
        calls.append((name, kwargs))
    return calls


def strip_tool_calls(text: str) -> str:
    return _TOOL_TRAIL_RE.sub("", _TOOL_RE.sub("", text)).strip()

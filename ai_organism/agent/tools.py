"""Tool registry, capability gating, and the tool-call format.

Agents call tools with one block per call and one ``<arg>`` per argument:

    <tool_call name="fs.write">
    <arg name="path">hello.py</arg>
    <arg name="text">
    print("quotes, `backticks` and \\n need no escaping")
    </arg>
    </tool_call>

Argument values are taken literally, so code survives the trip. Two older
spellings are still understood, for models that produce them anyway:

    <tool_call>name.path arg1="value" arg2="value"</tool_call>
    <tool_call>{"name": "name.path", "arguments": {"arg1": "value"}}</tool_call>

Anything that looks like a call but cannot be read without guessing is
*reported* (see :class:`ParsedReply`), never run and never dropped in silence.
"""
from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass, field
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
    # Exempts individual calls from ``requires_approval`` (for shell.exec: the
    # programs the Founder has cleared in ``shell_auto_approve``).
    auto_approve: Callable[["ToolContext", dict[str, str]], bool] | None = None

    def needs_approval(self, ctx: "ToolContext", args: dict[str, str]) -> bool:
        if not self.requires_approval:
            return False
        return not (self.auto_approve and self.auto_approve(ctx, args))


class ToolContext:
    """Bundle of per-turn services handed to tool functions."""

    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)


def granted(name: str, globs: list[str]) -> bool:
    return any(fnmatch.fnmatch(name, g) for g in globs)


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
# that spelling and emit it no matter what the prompt says. The pair must match
# (<tool_call>…</tool_code> is not a call).
_OPEN_RE = re.compile(r"<tool_(call|code)(\s[^<>]*|/)?>", re.IGNORECASE)
_CALL_TAG_RE = re.compile(r"<(/?)tool_(call|code)(?:\s[^<>]*|/)?>", re.IGNORECASE)
# Whatever opens first wins: a fence or an <untrusted> span that starts outside
# a call hides the calls inside it (an agent quoting someone else's call must
# not execute it), while a fence inside an argument is just file content. A
# fence starts a line; ``` in the middle of a sentence is not one.
_FENCE_RE = re.compile(r"^[ \t>]*(```|~~~)", re.MULTILINE)
_NEXT_RE = re.compile(r"<tool_(?:call|code)(?:\s[^<>]*|/)?>|^[ \t>]*(?:```|~~~)|<untrusted\b[^>]*>",
                      re.IGNORECASE | re.MULTILINE)
_UNTRUSTED_END_RE = re.compile(r"</untrusted>", re.IGNORECASE)
_NAME_ATTR_RE = re.compile(r"""\bname\s*=\s*(["'])(.*?)\1""")
_ATTR_RE = re.compile(r"""\s*([A-Za-z_][\w.\-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_WS_RE = re.compile(r"\s*")
_ARG_TAG_RE = re.compile(r"""<arg\s+name\s*=\s*(["'])([\w.\-]+)\1[^<>]*>""")
# An argument ends at the </arg> that is followed by another <arg>, the end of
# the call, or the end of the block — so a literal "</arg>" in file content
# does not cut the value short.
_AFTER_ARG_RE = re.compile(r"<arg\s+name\s*=|</?tool_(?:call|code)\b|\Z", re.IGNORECASE)
_LEGACY_ARG_RE = re.compile(
    r"""(?:([A-Za-z_][\w.\-]*)=)?("(?:\\.|[^"\\])*"|'[^']*'|[^\s"'=]\S*)(?=\s|\Z)""",
    re.DOTALL)

# Arguments whose exact whitespace matters. Everything else is trimmed.
_VERBATIM_ARGS = {"text", "old", "new"}

FORMAT_HELP = (
    "Use this format, with argument values written literally (no escaping):\n"
    '<tool_call name="tool.name">\n<arg name="key">value</arg>\n</tool_call>'
)


@dataclass
class ParsedReply:
    """What a model reply asked for.

    ``problems`` holds ``(tool_name, explanation)`` for every call that was
    present but not runnable. The runtime hands these back to the agent as
    failed tool results; before, such calls vanished and the agent went on
    believing it had acted.
    """
    calls: list[tuple[str, dict[str, str]]]
    problems: list[tuple[str, str]]
    prose: str
    # Things the agent should know about calls that did run.
    notes: list[str] = field(default_factory=list)


def _skip_ws(text: str, pos: int) -> int:
    return _WS_RE.match(text, pos).end()


def _arg_open(text: str, pos: int) -> re.Match[str] | None:
    """An ``<arg name=…>`` at ``pos``, white space aside."""
    return _ARG_TAG_RE.match(text, _skip_ws(text, pos))


def _follows_arg_close(text: str, start: int, pos: int) -> bool:
    """Is the last thing before ``pos`` (white space aside) a ``</arg>``?"""
    while pos > start and text[pos - 1].isspace():
        pos -= 1
    return text.endswith("</arg>", start, pos)


def _clean_value(key: str, raw: str) -> str:
    # A doubled </arg> is a common slip. It is one when the value closes more
    # arguments than it opens.
    extra = raw.count("</arg>") - len(re.findall(r"<arg\b", raw))
    stop = len(raw)
    while extra > 0:
        end = stop
        while end > 0 and raw[end - 1].isspace():
            end -= 1
        if not raw.endswith("</arg>", 0, end):
            break
        stop, extra = end - len("</arg>"), extra - 1
    raw = raw[:stop]
    if key not in _VERBATIM_ARGS:
        return raw.strip()
    # The line break right after <arg …> belongs to the markup.
    if raw.startswith("\r\n"):
        raw = raw[2:]
    elif raw.startswith("\n"):
        raw = raw[1:]
    if key in ("old", "new") and raw.endswith("\n"):
        raw = raw[:-1]
    return raw


def _find_arg_end(body: str, start: int) -> tuple[int, int] | None:
    """The ``</arg>`` ending the value at ``start``; skips calls quoted in it."""
    first = None
    depth = 0
    seen = start
    for m in re.compile(r"</arg>").finditer(body, start):
        if not _AFTER_ARG_RE.match(body, _skip_ws(body, m.end())):
            continue
        first = first or m.span()
        depth += sum(-1 if closing else 1
                     for closing, _ in _CALL_TAG_RE.findall(body, seen, m.start()))
        seen = m.start()
        if depth <= 0:
            return m.span()
    return first


def _parse_arg_blocks(body: str) -> tuple[dict[str, str] | None, str]:
    args: dict[str, str] = {}
    pos = 0
    while True:
        m = _arg_open(body, pos)
        if m is None:
            break
        name = m.group(2)
        end = _find_arg_end(body, m.end())
        # Models sometimes forget the last </arg>. The end of the call says where
        # the value stops, so nothing has to be guessed.
        stop, pos = end or (len(body), len(body))
        value = body[m.end():stop]
        if _ARG_TAG_RE.search(value) and not _CALL_TAG_RE.search(value):
            return None, f"argument {name!r} has no closing </arg>"
        if name in args:
            return None, f"argument {name!r} is given twice"
        args[name] = _clean_value(name, value)
    rest = body[re.compile(r"(?:\s*</arg>)*").match(body, pos).end():].strip()
    if rest:
        return None, f"unexpected text between arguments: {rest[:60]!r}"
    return args, ""


def _unquote(tok: str) -> str:
    if tok[:1] == '"':
        # POSIX rules: inside double quotes a backslash escapes only " and \.
        return re.sub(r'\\(["\\])', r"\1", tok[1:-1])
    if tok[:1] == "'":
        return tok[1:-1]
    return tok


def _parse_legacy_args(body: str) -> tuple[dict[str, str] | None, str]:
    """``key="value"`` pairs, read strictly.

    The previous reader used ``shlex``, which glues ``"a"b"c"`` together: a
    file containing ``print("hi")`` arrived as ``print(hi)`` and was reported
    as written. A value whose quotes do not line up is now refused.
    """
    args: dict[str, str] = {}
    pos = _skip_ws(body, 0)
    while pos < len(body):
        m = _LEGACY_ARG_RE.match(body, pos)
        if m is None:
            return None, ("the quotes in this call do not line up, so its "
                          "arguments cannot be read safely")
        key, val = m.group(1), _unquote(m.group(2))
        if key in _VERBATIM_ARGS and "\\n" in val and "\n" not in val:
            # In this one-line spelling a model can only write a multi-line file
            # as text="line1\\nline2". (Not needed, or wanted, with <arg>.)
            val = (val.replace("\\r\\n", "\n").replace("\\n", "\n")
                      .replace("\\t", "\t"))
        if key:
            args[key] = val
        elif "=" in m.group(2) and m.group(2)[0] not in "\"'":
            return None, f"cannot read argument {m.group(2)[:40]!r}"
        elif any(k != "_pos" for k in args):
            # body=all done now: the rest of the sentence would be lost.
            return None, f"{m.group(2)[:40]!r} belongs to no argument; put values in quotes"
        else:
            args["_pos"] = f"{args['_pos']} {val}" if args.get("_pos") else val
        pos = _skip_ws(body, m.end())
    return args, ""


def _parse_json_call(body: str) -> tuple[str, dict[str, str] | None, str]:
    try:
        obj = json.loads(body)
    except json.JSONDecodeError as e:
        return "?", None, f"not valid JSON: {e.msg}"
    if not isinstance(obj, dict) or not isinstance(obj.get("name"), str):
        return "?", None, 'JSON calls need a "name" and "arguments"'
    raw = obj.get("arguments", obj.get("args", {}))
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = None
    if not isinstance(raw, dict):
        return obj["name"], None, '"arguments" must be an object'
    return obj["name"], {
        str(k): v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        for k, v in raw.items() if v is not None
    }, ""


def _parse_call(attrs: str, body: str) -> tuple[str, dict[str, str] | None, str]:
    named = _NAME_ATTR_RE.search(attrs or "")
    if named:
        name = named.group(2).strip()
        if not body.strip() or _arg_open(body, 0):
            args, err = _parse_arg_blocks(body)
        else:
            args, err = _parse_legacy_args(body)
        if args is None:
            return name, None, err
        # <tool_call name="task.close" id="tk-1" status="abandoned">: leaving the
        # extra attributes out would run a different call from the one written.
        for m in _ATTR_RE.finditer(attrs):
            key, val = m.group(1), m.group(2) if m.group(2) is not None else m.group(3)
            if key != "name":
                if key in args:
                    return name, None, f"argument {key!r} is given twice"
                args[key] = val
        return name, args, ""
    stripped = body.strip()
    if stripped.startswith("{"):
        return _parse_json_call(stripped)
    head = re.match(r"([\w.\-]+)(?=\s|\Z|<arg)", stripped)
    if head is None:
        return "?", None, "no tool name"
    rest = stripped[head.end():]
    if _arg_open(rest, 0):
        args, err = _parse_arg_blocks(rest)
    else:
        args, err = _parse_legacy_args(rest)
    return head.group(1), args, err


def _find_call_end(text: str, start: int, kind: str,
                   complete: bool) -> tuple[int, int] | None:
    """Span of the closing tag for the call whose body begins at ``start``.

    A call with ``<arg>`` blocks may carry a file that itself talks about tool
    calls. So nested pairs are skipped, and a closing tag that does not follow
    ``</arg>`` is taken as content unless another call (or nothing) comes next;
    in that case the last ``</arg>`` was forgotten. A new call right after
    ``</arg>`` means the closing ``</tool_call>`` was forgotten.

    ``complete`` means the model finished its reply. Then a call whose arguments
    are all closed is accepted even without its own closing tag.
    """
    if not _arg_open(text, start):
        for m in _CALL_TAG_RE.finditer(text, start):
            if m.group(1) and m.group(2).lower() == kind:
                return m.span()
        return None
    depth = 1
    fallback = None
    for m in _CALL_TAG_RE.finditer(text, start):
        after_arg = _follows_arg_close(text, start, m.start())
        if not m.group(1):
            if depth == 1 and after_arg:
                return m.start(), m.start()
            depth += 1
            continue
        after = _skip_ws(text, m.end())
        last = after == len(text) or bool(_OPEN_RE.match(text, after))
        if after_arg and last and fallback is None and m.group(2).lower() == kind:
            fallback = m.span()
        if depth > 1:
            depth -= 1
        elif m.group(2).lower() == kind and (after_arg or last):
            return m.span()
    # An unpaired "<tool_call>" in the content threw the count off: settle for
    # the first properly closed end that is followed by a call or by nothing.
    if fallback:
        return fallback
    if complete and depth == 1 and _follows_arg_close(text, start, len(text)):
        return len(text), len(text)
    return None


def _open_ended_args(rest: str) -> dict[str, str] | None:
    """Arguments of a finished reply that just stops after a long text.

    Models do this at the end of big files. Only for free text, where running to
    the end of the reply is the obvious reading; a command or an id is refused.
    """
    args, err = _parse_arg_blocks(rest)
    if args is None or err or not args:
        return None
    return args if list(args)[-1] in ("text", "body", "description") else None


def _quoted_name(m: re.Match[str], text: str) -> str:
    """The tool a call names, for calls that are not run."""
    named = _NAME_ATTR_RE.search(m.group(2) or "")
    if named:
        return named.group(2)
    head = re.compile(r"\s*([\w.\-]+)").match(text, m.end())
    return head.group(1) if head else "?"


def parse_reply(text: str, *, complete: bool = True) -> ParsedReply:
    """Split a model reply into runnable calls, unreadable calls, and prose.

    Pass ``complete=False`` when the reply was cut off by its length limit.
    """
    calls: list[tuple[str, dict[str, str]]] = []
    problems: list[tuple[str, str]] = []
    notes: list[str] = []
    prose: list[str] = []
    pos = 0
    untrusted_can_end = True
    while True:
        m = _NEXT_RE.search(text, pos)
        if m is None:
            prose.append(text[pos:])
            break
        token = m.group(0)
        if token.endswith(("```", "~~~")):
            end_m = next((f for f in _FENCE_RE.finditer(text, m.end())
                          if f.group(1) == token[-3:]), None)
            if end_m is None:  # unclosed fence: treat the marker as plain text
                prose.append(text[pos:m.end()])
                pos = m.end()
                continue
            hidden = _OPEN_RE.search(text, m.end(), end_m.start())
            if hidden:
                problems.append((_quoted_name(hidden, text), (
                    "not run: this call was inside a code fence, which marks "
                    "quoted text. If you meant to run it, send it again without "
                    "the fence.")))
            prose.append(text[pos:end_m.end()])
            pos = end_m.end()
            continue
        if token[1:10].lower() == "untrusted":
            end_m = _UNTRUSTED_END_RE.search(text, m.end()) if untrusted_can_end else None
            untrusted_can_end = end_m is not None
            stop = end_m.end() if end_m else m.end()
            prose.append(text[pos:stop])
            pos = stop
            continue
        prose.append(text[pos:m.start()])
        open_m = _OPEN_RE.match(text, m.start())
        kind, attrs = open_m.group(1).lower(), open_m.group(2) or ""
        if attrs.rstrip().endswith("/"):  # <tool_call name="fs.list"/>
            attrs = attrs.rstrip()[:-1]
            span = (open_m.end(), open_m.end())
        else:
            span = _find_call_end(text, open_m.end(), kind, complete)
        if span is None:
            rest = text[open_m.end():]
            name = _quoted_name(open_m, text)
            open_ended = (_open_ended_args(rest)
                          if complete and _NAME_ATTR_RE.search(attrs) else None)
            if open_ended is not None:
                calls.append((name, open_ended))
                notes.append(
                    f"Your {name} call had no closing tags, so everything up to the end of "
                    "your reply was used. Check the end of the result, and close calls with "
                    "</arg> and </tool_call>.")
                break
            problems.append((name, (
                "not run: this call never reached its closing tag"
                + (". Send it again and end it with </arg> and </tool_call>."
                   if complete else
                   ", because the reply hit its length limit. Send it again; for "
                   "a long file, write the first part with fs.write and add the "
                   "rest with fs.append."))))
            break
        if text[open_m.start() - 1:open_m.start()] == "`" and text[span[1]:span[1] + 1] == "`":
            problems.append((_quoted_name(open_m, text), (
                "not run: this call was between backticks, which marks quoted text.")))
            prose.append(text[open_m.start():span[1]])
            pos = span[1]
            continue
        body = text[open_m.end():span[0]]
        pos = span[1]
        if not attrs.strip() and not body.strip():
            continue
        name, args, err = _parse_call(attrs, body)
        if args is None:
            problems.append((name, f"not run: {err}. {FORMAT_HELP}"))
        else:
            calls.append((name, args))
    left = "".join(prose).strip()
    if calls and re.search(r"</arg>|</tool_(?:call|code)>", left):
        notes.append(
            "There were closing tags left over after your calls. If you wrote a file that "
            "contains such tags itself, it may have ended too early: read it back.")
    return ParsedReply(calls, problems, left, notes)


def defang(text: str) -> str:
    """Break tool-call and <untrusted> markup in text from someone else, so that
    quoting it back can neither run anything nor fake an envelope."""
    return re.sub(r"<\s*(/?)\s*(tool_call|tool_code|untrusted)\b", r"[\1\2", text,
                  flags=re.IGNORECASE)


def parse_tool_calls(text: str) -> list[tuple[str, dict[str, str]]]:
    return parse_reply(text).calls


def strip_tool_calls(text: str) -> str:
    return parse_reply(text).prose

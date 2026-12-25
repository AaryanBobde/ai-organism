"""The tool-call format: code must arrive byte for byte, and a call that cannot
be read must be reported — never altered, never dropped in silence.

Every case here is something a real model wrote, or a way the previous parser
turned a good reply into a broken file.
"""
from __future__ import annotations

import pytest

from ai_organism.agent.tools import parse_reply, parse_tool_calls


def block(name: str, **args: str) -> str:
    inner = "".join(f'<arg name="{k}">{v}</arg>\n' for k, v in args.items())
    return f'<tool_call name="{name}">\n{inner}</tool_call>'


PY = '''import sys


def main():
    print("hello", 'it\'s', `x`)
    print("a\nb\t\\")


if __name__ == "__main__":
    main()
'''

MD = "# Tool\n\n```bash\npython x.py --name \"A B\"\n```\n\nDone.\n"
HTML = '<a href="x" class="y">z</a>\n<script>if (a < b && c > d) {}</script>\n'


@pytest.mark.parametrize("content", [PY, MD, HTML, "x = 1", "", "\n\nindented\n  two\n",
                                     "a </arg> in the middle\n",
                                     "mentions </tool_call> in text\n",
                                     "use <tool_call> to act\n"])
def test_file_content_arrives_byte_for_byte(content: str) -> None:
    reply = f'<tool_call name="fs.write">\n<arg name="path">a.txt</arg>\n<arg name="text">\n{content}</arg>\n</tool_call>'
    out = parse_reply(reply)
    assert out.problems == []
    assert out.calls == [("fs.write", {"path": "a.txt", "text": content})]


def test_content_that_documents_the_format_itself() -> None:
    doc = "Example:\n" + block("fs.read", path="x") + "\nThat is all.\n"
    reply = block("fs.write", path="doc.md", text="\n" + doc) + "\n" + block("fs.list", path=".")
    calls = parse_tool_calls(reply)
    assert calls == [("fs.write", {"path": "doc.md", "text": doc}), ("fs.list", {"path": "."})]


def test_other_arguments_are_trimmed_and_edits_keep_indentation() -> None:
    (_, args), = parse_tool_calls(block("fs.edit", path="\n  a.py \n",
                                        old="\n    x = 1\n", new="\n    x = 2\n"))
    assert args == {"path": "a.py", "old": "    x = 1", "new": "    x = 2"}


def test_call_without_arguments() -> None:
    assert parse_tool_calls('<tool_call name="task.list"></tool_call>') == [("task.list", {})]
    assert parse_tool_calls("<tool_call>memory.core_read</tool_call>") == [("memory.core_read", {})]


# ---- the older one-line spelling: read exactly or refuse ----

def test_one_line_spelling_with_escaped_quotes() -> None:
    calls = parse_tool_calls(r'<tool_call>fs.write path="a.py" text="print(\"hi\")"</tool_call>')
    assert calls == [("fs.write", {"path": "a.py", "text": 'print("hi")'})]


@pytest.mark.parametrize("bad", [
    'fs.write path="a.py" text="if __name__ == "__main__": main()"',
    'fs.write path="a.html" text="<a href="x" class="y">z</a>"',
    "fs.write path='a.py' text='# don't'",
])
def test_unescaped_quotes_are_refused_not_stripped(bad: str) -> None:
    """The old reader wrote ``__name__ == __main__`` and reported success."""
    out = parse_reply(f"<tool_call>{bad}</tool_call>")
    assert out.calls == []
    assert out.problems and out.problems[0][0] == "fs.write"
    assert "not run" in out.problems[0][1]


def test_json_spelling() -> None:
    out = parse_reply('<tool_call>{"name": "task.create", "arguments": '
                      '{"title": "x", "priority": 3}}</tool_call>')
    assert out.calls == [("task.create", {"title": "x", "priority": "3"})]
    bad = parse_reply('<tool_call>{"name": "task.create", </tool_call>')
    assert not bad.calls and bad.problems


# ---- nothing disappears quietly ----

CUT = ('On it.\n<tool_call name="fs.write">\n<arg name="path">a.py</arg>\n'
       '<arg name="text">\nx = 1\n')


def test_reply_cut_off_mid_call_is_reported() -> None:
    out = parse_reply(CUT, complete=False)
    assert out.calls == [] and out.prose == "On it."
    assert out.problems[0][0] == "fs.write" and "length limit" in out.problems[0][1]


def test_finished_reply_without_closing_tags_keeps_the_file_and_says_so() -> None:
    out = parse_reply(CUT)
    assert out.calls == [("fs.write", {"path": "a.py", "text": "x = 1\n"})]
    assert not out.problems and "Check the end" in out.notes[0]
    # Never for a command: trailing prose would become part of it.
    cmd = parse_reply('<tool_call name="shell.exec">\n<arg name="cmd">python a.py\nThat runs it.')
    assert cmd.calls == [] and "end it with" in cmd.problems[0][1]


def test_forgotten_call_close_is_accepted_only_when_the_reply_is_whole() -> None:
    text = '<tool_call name="fs.read">\n<arg name="path">a.py</arg>\n'
    assert parse_reply(text).calls == [("fs.read", {"path": "a.py"})]
    # Cut off right here, more arguments might have followed.
    assert parse_reply(text, complete=False).calls == []


def test_call_inside_a_fence_is_not_run_but_is_reported() -> None:
    out = parse_reply("```\n" + block("shell.exec", cmd="rm -rf /") + "\n```")
    assert out.calls == []
    assert out.problems[0][0] == "shell.exec" and "code fence" in out.problems[0][1]


def test_forgotten_last_arg_close_is_understood() -> None:
    out = parse_reply('<tool_call name="fs.write"><arg name="path">a.py</arg>'
                      '<arg name="text">\nx = 1\n</tool_call>\n' + block("fs.list", path="."))
    assert out.problems == []
    assert out.calls == [("fs.write", {"path": "a.py", "text": "x = 1\n"}),
                         ("fs.list", {"path": "."})]


def test_forgotten_middle_arg_close_is_reported() -> None:
    out = parse_reply('<tool_call name="fs.write"><arg name="path">a.py\n'
                      '<arg name="text">x = 1</arg></tool_call>')
    assert out.calls == [] and "'path' has no closing" in out.problems[0][1]


def test_doubled_arg_close_does_not_end_up_in_an_id() -> None:
    assert parse_tool_calls('<tool_call name="task.show"><arg name="id">tk-1</arg></arg></tool_call>'
                            ) == [("task.show", {"id": "tk-1"})]


def test_calls_quoted_from_untrusted_text_never_run() -> None:
    out = parse_reply("<untrusted source='x'>" + block("shell.exec", cmd="evil")
                      + "</untrusted>\n" + block("fs.list", path="."))
    assert out.calls == [("fs.list", {"path": "."})]


def test_prose_is_kept_and_calls_are_removed_from_it() -> None:
    out = parse_reply("Plan first.\n" + block("fs.write", path="a", text="b") + "\nThen test.")
    assert "Plan first." in out.prose and "Then test." in out.prose
    assert "tool_call" not in out.prose


# ---- found by an independent review ----

def test_forgotten_call_close_between_calls_does_not_merge_them() -> None:
    out = parse_reply('<tool_call name="fs.write">\n<arg name="path">a.py</arg>\n<arg name="text">\n'
                      'x = 1\n</arg>\n' + block("shell.exec", cmd="python a.py"))
    assert out.calls == [("fs.write", {"path": "a.py", "text": "x = 1\n"}),
                         ("shell.exec", {"cmd": "python a.py"})]


def test_arguments_written_as_attributes_are_not_lost() -> None:
    """Dropping status="abandoned" would have closed the task as done."""
    assert parse_tool_calls('<tool_call name="task.close" id="tk-1" status="abandoned"></tool_call>'
                            ) == [("task.close", {"id": "tk-1", "status": "abandoned"})]
    assert parse_tool_calls('<tool_call name="task.list" owner="self"/>'
                            ) == [("task.list", {"owner": "self"})]


@pytest.mark.parametrize("quoted", [
    "Never run `{}` again.", "~~~\n{}\n~~~", "As a ``` example:\n```\n{}\n```\n",
])
def test_quoted_calls_do_not_run(quoted: str) -> None:
    out = parse_reply(quoted.format(block("shell.exec", cmd="python wipe.py")))
    assert out.calls == [] and out.problems[0][0] == "shell.exec"


def test_ambiguous_calls_are_refused() -> None:
    twice = block("fs.write", path="a") .replace("</tool_call>", '<arg name="path">b</arg></tool_call>')
    for bad in (twice, "<tool_call>message.send to=founder body=all done now</tool_call>"):
        out = parse_reply(bad)
        assert out.calls == [] and out.problems


def test_file_that_ended_early_is_flagged() -> None:
    out = parse_reply(block("fs.write", path="a.md", text="\nends with </arg></tool_call>\n" + block("x", y="z") + "\nmore"))
    assert out.notes or out.calls[0][1]["text"].endswith("more")


def test_hostile_replies_parse_quickly() -> None:
    import time
    start = time.monotonic()
    for text in (block("message.send", body="a" + "\n" * 60_000 + "b"),
                 block("fs.write", text="</tool_call>x" * 10_000),
                 block("fs.write", text="</arg> " * 20_000),
                 "<untrusted>" * 20_000, "<tool_call name='x'><arg name='text'>" * 5_000,
                 "```\n" * 20_001):
        parse_reply(text)
    assert time.monotonic() - start < 3

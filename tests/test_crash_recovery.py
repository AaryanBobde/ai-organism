"""Crash recovery, replay, and workspace sandboxing."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ai_organism.agent.agent import Agent
from ai_organism.agent.builtin_tools import register_builtin_tools
from ai_organism.agent.recovery import (
    begin_turn,
    fail_turn,
    finish_turn,
    sweep_crashed_turns,
)
from ai_organism.agent.runtime import Runtime
from ai_organism.agent.sandbox import SandboxError, resolve_in_workspace
from ai_organism.agent.tools import ToolContext, ToolRegistry
from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.bus import MessageBus
from ai_organism.cli import app as cli_app
from ai_organism.config import load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.llm.gateway import LLMGateway
from mock_llm import MockBackend
from ai_organism.org import OrgRegistry
from ai_organism.scheduler import Scheduler
from ai_organism.storage.paths import Paths
from ai_organism.tasks import TaskRegistry
from ai_organism.reviews import ReviewStore


@pytest.fixture
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _seeded(ws: Paths):
    roles = load_role_templates(ws.roles_dir)
    reg = OrgRegistry(ws.db_path)
    name_to_id = seed_default_org(ws, reg, roles)
    return reg, name_to_id, roles


def _build_runtime(ws: Paths) -> tuple[Runtime, MessageBus]:
    bus = MessageBus(ws.db_path)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    gw = LLMGateway(MockBackend(), db_path=ws.db_path)
    return Runtime(
        paths=ws, gateway=gw, bus=bus, tools=tools,
        company_name="X", company_mission="m", product_brief="p",
        review_period_turns=10, max_steps=2,
    ), bus


# ---------- migration v3: turn_runs table ----------

def test_turn_runs_table_exists(workspace: Paths) -> None:
    with connect(workspace.db_path) as c:
        cols = [r["name"] for r in c.execute("PRAGMA table_info(turn_runs)").fetchall()]
    for need in ("id", "agent_id", "started_ts", "finished_ts", "status",
                 "turn_id", "error", "pid"):
        assert need in cols, f"turn_runs missing column {need}"


# ---------- crash recovery: happy path ----------

def test_run_turn_writes_done_turn_run(workspace: Paths) -> None:
    reg, name_to_id, roles = _seeded(workspace)
    runtime, _ = _build_runtime(workspace)
    ada = Agent.hydrate(workspace, reg.get(name_to_id["Ada"]), roles["ceo"])
    asyncio.run(runtime.run_turn(ada))

    with connect(workspace.db_path) as c:
        rows = c.execute(
            "SELECT status, turn_id, error FROM turn_runs WHERE agent_id=?",
            (name_to_id["Ada"],),
        ).fetchall()
    assert len(rows) == 1
    r = rows[0]
    assert r["status"] == "done"
    assert r["turn_id"] is not None
    assert r["error"] is None


# ---------- crash recovery: simulate kill + sweep ----------

def test_simulated_kill_mid_turn_is_swept_to_crashed(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    # Begin a turn but never finish it — simulates a kill -9 between begin and commit.
    run = begin_turn(workspace.db_path, bab)

    swept = sweep_crashed_turns(workspace.db_path)
    assert run.id in swept

    with connect(workspace.db_path) as c:
        row = c.execute(
            "SELECT status, finished_ts, error FROM turn_runs WHERE id=?", (run.id,)
        ).fetchone()
        audit = c.execute(
            "SELECT actor_id, detail FROM audit_log WHERE event='turn.crashed'"
        ).fetchall()
    assert row["status"] == "crashed"
    assert row["finished_ts"] is not None
    assert row["error"] == "swept on restart"
    assert any(a["actor_id"] == bab for a in audit)


def test_sweep_is_idempotent(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    begin_turn(workspace.db_path, name_to_id["Babbage"])

    first = sweep_crashed_turns(workspace.db_path)
    second = sweep_crashed_turns(workspace.db_path)
    assert len(first) == 1
    assert second == []


def test_run_turn_failure_marks_failed(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    run = begin_turn(workspace.db_path, bab)
    fail_turn(workspace.db_path, run, error="RuntimeError: boom")
    with connect(workspace.db_path) as c:
        row = c.execute(
            "SELECT status, error FROM turn_runs WHERE id=?", (run.id,)
        ).fetchone()
    assert row["status"] == "failed"
    assert "boom" in row["error"]


def test_runtime_exception_marks_failed(workspace: Paths, monkeypatch) -> None:
    reg, name_to_id, roles = _seeded(workspace)
    runtime, _ = _build_runtime(workspace)
    ada = Agent.hydrate(workspace, reg.get(name_to_id["Ada"]), roles["ceo"])

    async def _boom(req):
        raise RuntimeError("backend exploded")
    runtime.gateway._backend.complete = _boom  # type: ignore[attr-defined]

    with pytest.raises(RuntimeError):
        asyncio.run(runtime.run_turn(ada))

    with connect(workspace.db_path) as c:
        rows = c.execute(
            "SELECT status, error FROM turn_runs WHERE agent_id=?",
            (name_to_id["Ada"],),
        ).fetchall()
    assert any(r["status"] == "failed" and "backend exploded" in (r["error"] or "")
               for r in rows)


def test_no_turn_row_when_run_fails(workspace: Paths) -> None:
    """If run_turn raises, no `turns` row should be committed.

    This is the invariant that lets crash recovery re-run cleanly: an orphan
    turn_runs row with no matching `turns` row means the work didn't count.
    """
    reg, name_to_id, roles = _seeded(workspace)
    runtime, _ = _build_runtime(workspace)
    ada = Agent.hydrate(workspace, reg.get(name_to_id["Ada"]), roles["ceo"])

    async def _boom(req):
        raise RuntimeError("backend exploded")
    runtime.gateway._backend.complete = _boom  # type: ignore[attr-defined]

    with pytest.raises(RuntimeError):
        asyncio.run(runtime.run_turn(ada))

    with connect(workspace.db_path) as c:
        n = c.execute(
            "SELECT COUNT(*) AS n FROM turns WHERE agent_id=?",
            (name_to_id["Ada"],),
        ).fetchone()["n"]
    assert n == 0


def test_scheduler_init_sweeps_crashed_turns(workspace: Paths) -> None:
    reg, name_to_id, roles = _seeded(workspace)
    # Orphan a turn (simulate a previous-process crash).
    begin_turn(workspace.db_path, name_to_id["Ada"])
    runtime, _ = _build_runtime(workspace)
    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime, roles=roles)

    assert len(sched.swept_on_init) == 1
    with connect(workspace.db_path) as c:
        n_running = c.execute(
            "SELECT COUNT(*) AS n FROM turn_runs WHERE status='running'"
        ).fetchone()["n"]
    assert n_running == 0


# ---------- workspace sandboxing ----------

def test_workspace_dir_is_per_agent(workspace: Paths) -> None:
    a = workspace.workspace_dir("agent-a")
    b = workspace.workspace_dir("agent-b")
    assert a != b
    assert a.exists() and b.exists()
    assert a.name == "workspace"
    assert a.parent.name == "agent-a"


def test_resolve_in_workspace_blocks_dotdot(workspace: Paths) -> None:
    ws = workspace.workspace_dir("x")
    with pytest.raises(SandboxError):
        resolve_in_workspace(ws, "../../../etc/passwd")


def test_resolve_in_workspace_blocks_absolute(workspace: Paths) -> None:
    ws = workspace.workspace_dir("x")
    with pytest.raises(SandboxError):
        resolve_in_workspace(ws, str(workspace.root / "data" / "ai_organism.sqlite"))


def test_resolve_in_workspace_allows_subdir(workspace: Paths) -> None:
    ws = workspace.workspace_dir("x")
    target = resolve_in_workspace(ws, "src/main.py")
    assert str(target).startswith(str(ws))


def _ctx(ws: Paths, agent_id: str) -> ToolContext:
    return ToolContext(
        agent_id=agent_id,
        core_memory=None, episodic=None,
        bus=MessageBus(ws.db_path),
        tasks=TaskRegistry(ws.db_path),
        reviews=ReviewStore(ws.db_path),
        registry=OrgRegistry(ws.db_path),
        current_period="P0001",
        paths=ws,
    )


def _get_tool(name: str):
    reg = ToolRegistry()
    register_builtin_tools(reg)
    return reg.get(name)


def test_fs_write_then_read_roundtrip(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    ctx = _ctx(workspace, bab)
    fs_write = _get_tool("fs.write")
    fs_read = _get_tool("fs.read")

    res = asyncio.run(fs_write.fn(ctx, {"path": "notes/hello.txt", "text": "hi there"}))
    assert res.ok
    assert (workspace.workspace_dir(bab) / "notes" / "hello.txt").read_text() == "hi there"

    out = asyncio.run(fs_read.fn(ctx, {"path": "notes/hello.txt"}))
    assert out.ok and out.output == "hi there"


def test_literal_newlines_are_unescaped_only_in_the_one_line_spelling(workspace: Paths) -> None:
    """In the one-line spelling models can only write a multi-line file as
    text="line1\\nline2". A real PR shipped with literal \\n in it, so the
    parser unescapes there. fs.write itself writes what it is given: a one-line
    script such as print("a\\nb") must keep its backslash."""
    from ai_organism.agent.tools import parse_tool_calls
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    ctx = _ctx(workspace, bab)
    fs_write = _get_tool("fs.write")

    (_, args), = parse_tool_calls(
        r'<tool_call>fs.write path="docs/plan.md" text="# Plan\n\n- step one\n\t- sub"</tool_call>')
    res = asyncio.run(fs_write.fn(ctx, args))
    assert res.ok
    got = (workspace.workspace_dir(bab) / "docs" / "plan.md").read_text()
    assert got == "# Plan\n\n- step one\n\t- sub"

    # Text that already contains real newlines is written verbatim —
    # a literal backslash-n in it is presumed intentional.
    one_line = r'print("a\nb")'
    assert asyncio.run(fs_write.fn(ctx, {"path": "x.py", "text": one_line})).ok
    assert (workspace.workspace_dir(bab) / "x.py").read_text() == one_line
    mixed = "real\nnewline with a literal \\n kept"
    res = asyncio.run(fs_write.fn(ctx, {"path": "docs/mixed.md", "text": mixed}))
    assert res.ok
    assert (workspace.workspace_dir(bab) / "docs" / "mixed.md").read_text() == mixed


def test_fs_write_rejects_path_traversal(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    ctx = _ctx(workspace, bab)
    fs_write = _get_tool("fs.write")

    res = asyncio.run(fs_write.fn(ctx, {"path": "../../../escape.txt", "text": "x"}))
    assert not res.ok and "sandbox" in res.output.lower()
    # Confirm the file was NOT created anywhere under the workspace root.
    assert not (workspace.root / "escape.txt").exists()
    assert not (workspace.data_dir / "escape.txt").exists()


def test_fs_read_rejects_absolute_path(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    ctx = _ctx(workspace, bab)
    fs_read = _get_tool("fs.read")
    # Even reading the AI Organism DB itself must be denied.
    res = asyncio.run(fs_read.fn(ctx, {"path": str(workspace.db_path)}))
    assert not res.ok and "sandbox" in res.output.lower()


def test_fs_list_lists_workspace(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    ws = workspace.workspace_dir(bab)
    (ws / "a.txt").write_text("a")
    (ws / "sub").mkdir()
    ctx = _ctx(workspace, bab)
    out = asyncio.run(_get_tool("fs.list").fn(ctx, {"path": "."}))
    assert out.ok
    assert "a.txt" in out.output
    assert "sub" in out.output


def test_shell_exec_runs_inside_workspace(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    ctx = _ctx(workspace, bab)

    # Touch a file via shell, then verify it landed inside the workspace.
    import sys
    cmd = (
        f'"{sys.executable}" -c "from pathlib import Path; '
        f"Path('hello.txt').write_text('shell-ok')\""
    )
    out = asyncio.run(_get_tool("shell.exec").fn(ctx, {"cmd": cmd, "timeout": "20"}))
    assert out.ok, out.output
    assert (workspace.workspace_dir(bab) / "hello.txt").read_text() == "shell-ok"
    # And not anywhere outside.
    assert not (workspace.root / "hello.txt").exists()


def test_shell_exec_timeout(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    ctx = _ctx(workspace, bab)

    import sys
    cmd = f'"{sys.executable}" -c "import time; time.sleep(5)"'
    out = asyncio.run(_get_tool("shell.exec").fn(ctx, {"cmd": cmd, "timeout": "1"}))
    assert not out.ok
    assert "timed out" in out.output.lower()


# ---------- replay CLI ----------

def test_replay_cli_renders_turns_from_n(workspace: Paths, monkeypatch) -> None:
    reg, name_to_id, roles = _seeded(workspace)
    runtime, _ = _build_runtime(workspace)
    ada = Agent.hydrate(workspace, reg.get(name_to_id["Ada"]), roles["ceo"])
    # Two turns so we have a non-trivial range to replay.
    asyncio.run(runtime.run_turn(ada))
    asyncio.run(runtime.run_turn(ada))

    monkeypatch.chdir(workspace.root)
    runner = CliRunner()
    result = runner.invoke(cli_app, ["replay", "--from-turn", "1"])
    assert result.exit_code == 0, result.output
    assert "Replay from turn 1" in result.output
    # Each turn line includes the agent id.
    assert name_to_id["Ada"] in result.output


def test_replay_cli_rejects_unknown_turn(workspace: Paths, monkeypatch) -> None:
    monkeypatch.chdir(workspace.root)
    runner = CliRunner()
    result = runner.invoke(cli_app, ["replay", "--from-turn", "999"])
    assert result.exit_code != 0
    assert "no turn" in result.output.lower()


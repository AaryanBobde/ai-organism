"""Deliverables pipeline: artifacts frozen at task closure + the dashboard's
Work board / Deliverables views."""
from __future__ import annotations

import asyncio
import io
import zipfile
from pathlib import Path

import pytest

from ai_organism.agent.builtin_tools import register_builtin_tools
from ai_organism.agent.tools import ToolContext, ToolRegistry
from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.config import load_role_templates
from ai_organism.db import init_db
from ai_organism.org import OrgRegistry
from ai_organism.storage.paths import Paths
from ai_organism.tasks import TaskRegistry
from ai_organism.tasks.artifacts import ArtifactStore


@pytest.fixture()
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _seeded(workspace: Paths):
    reg = OrgRegistry(workspace.db_path)
    roles = load_role_templates(workspace.roles_dir)
    name_to_id = seed_default_org(workspace, reg, roles)
    return reg, name_to_id


def _tool(name: str):
    reg = ToolRegistry()
    register_builtin_tools(reg)
    t = reg.get(name)
    assert t is not None, f"tool {name} not registered"
    return t


def _close_ctx(workspace: Paths, agent_id: str, **over) -> ToolContext:
    kw = dict(
        agent_id=agent_id,
        tasks=TaskRegistry(workspace.db_path),
        registry=OrgRegistry(workspace.db_path),
        paths=workspace,
        auto_verify_enabled=True,
    )
    kw.update(over)
    return ToolContext(**kw)


def _store(workspace: Paths) -> ArtifactStore:
    return ArtifactStore(workspace.db_path, workspace.deliverables_dir)


# ---------------------------------------------------------------------------
# ArtifactStore
# ---------------------------------------------------------------------------


def test_artifact_store_freezes_a_copy(workspace: Paths) -> None:
    ws = workspace.workspace_dir("agent-1")
    src = ws / "plan.md"
    src.write_text("v1 of the plan", encoding="utf-8")

    store = _store(workspace)
    rec = store.attach(task_id="tk-x", agent_id="agent-1", src=src, rel_name="plan.md")
    assert rec.name == "plan.md"
    assert rec.size_bytes == len("v1 of the plan")
    assert store.get(rec.id) == rec
    assert [a.id for a in store.list(task_id="tk-x")] == [rec.id]

    # The deliverable is a snapshot: later workspace edits don't touch it.
    src.write_text("v2 rewritten after closure", encoding="utf-8")
    frozen = store.file_path(rec)
    assert frozen.read_text(encoding="utf-8") == "v1 of the plan"

    # Re-attaching the same name overwrites instead of duplicating.
    rec2 = store.attach(task_id="tk-x", agent_id="agent-1", src=src, rel_name="plan.md")
    assert len(store.list(task_id="tk-x")) == 1
    assert store.file_path(rec2).read_text(encoding="utf-8").startswith("v2")


def test_artifact_store_rejects_bad_names(workspace: Paths) -> None:
    ws = workspace.workspace_dir("agent-1")
    src = ws / "f.txt"
    src.write_text("x", encoding="utf-8")
    store = _store(workspace)
    with pytest.raises(ValueError):
        store.attach(task_id="tk-x", agent_id="a", src=src, rel_name="../escape.txt")
    with pytest.raises(ValueError):
        store.attach(task_id="tk-x", agent_id="a", src=src, rel_name="/abs.txt")


# ---------------------------------------------------------------------------
# task.close artifacts=...
# ---------------------------------------------------------------------------


def test_close_with_artifacts_attaches_and_sets_evidence(workspace: Paths) -> None:
    reg, ids = _seeded(workspace)
    lov, bab = ids["Lovelace"], ids["Babbage"]
    tr = TaskRegistry(workspace.db_path)
    task = tr.create(title="write the report", creator_id=lov, owner_id=bab)

    ws = workspace.workspace_dir(bab)
    (ws / "report.md").write_text("# Findings\nAll good.", encoding="utf-8")
    (ws / "sub").mkdir(exist_ok=True)
    (ws / "sub" / "data.json").write_text('{"n": 1}', encoding="utf-8")

    close = _tool("task.close")
    res = asyncio.run(close.fn(
        _close_ctx(workspace, bab),
        {"id": task.id, "artifacts": "report.md, sub/data.json"}))
    assert res.ok, res.output
    assert "deliverables:" in res.output

    rec = tr.get(task.id)
    assert rec.status == "done"
    assert (rec.evidence_uri or "").startswith("artifact:")

    arts = _store(workspace).list(task_id=task.id)
    assert sorted(a.name for a in arts) == ["report.md", "sub/data.json"]
    assert all(a.agent_id == bab for a in arts)


def test_close_missing_artifact_refused_task_stays_open(workspace: Paths) -> None:
    reg, ids = _seeded(workspace)
    lov, bab = ids["Lovelace"], ids["Babbage"]
    tr = TaskRegistry(workspace.db_path)
    task = tr.create(title="ghost file", creator_id=lov, owner_id=bab)

    close = _tool("task.close")
    res = asyncio.run(close.fn(
        _close_ctx(workspace, bab), {"id": task.id, "artifacts": "nope.md"}))
    assert not res.ok and "not closed" in res.output
    assert tr.get(task.id).status == "open"
    assert _store(workspace).list(task_id=task.id) == []


def test_close_artifact_escape_refused(workspace: Paths) -> None:
    reg, ids = _seeded(workspace)
    lov, bab = ids["Lovelace"], ids["Babbage"]
    tr = TaskRegistry(workspace.db_path)
    task = tr.create(title="sneaky", creator_id=lov, owner_id=bab)

    close = _tool("task.close")
    res = asyncio.run(close.fn(
        _close_ctx(workspace, bab),
        {"id": task.id, "artifacts": "../../secret.txt"}))
    assert not res.ok and "not closed" in res.output
    assert tr.get(task.id).status == "open"


def test_close_artifact_caps(workspace: Paths) -> None:
    reg, ids = _seeded(workspace)
    lov, bab = ids["Lovelace"], ids["Babbage"]
    tr = TaskRegistry(workspace.db_path)
    ws = workspace.workspace_dir(bab)
    (ws / "big.bin").write_bytes(b"x" * 100)
    (ws / "a.txt").write_text("a", encoding="utf-8")
    (ws / "b.txt").write_text("b", encoding="utf-8")
    close = _tool("task.close")

    task = tr.create(title="too big", creator_id=lov, owner_id=bab)
    res = asyncio.run(close.fn(
        _close_ctx(workspace, bab, artifact_max_bytes=10),
        {"id": task.id, "artifacts": "big.bin"}))
    assert not res.ok and "too large" in res.output
    assert tr.get(task.id).status == "open"

    res = asyncio.run(close.fn(
        _close_ctx(workspace, bab, artifact_max_count=1),
        {"id": task.id, "artifacts": "a.txt,b.txt"}))
    assert not res.ok and "too many artifacts" in res.output
    assert tr.get(task.id).status == "open"


def test_artifacts_satisfy_evidence_requirement(workspace: Paths) -> None:
    reg, ids = _seeded(workspace)
    lov, bab = ids["Lovelace"], ids["Babbage"]
    tr = TaskRegistry(workspace.db_path)
    task = tr.create(title="strict mode", creator_id=lov, owner_id=bab)
    (workspace.workspace_dir(bab) / "proof.txt").write_text("done", encoding="utf-8")

    close = _tool("task.close")
    # Without evidence or artifacts, strict mode refuses...
    res = asyncio.run(close.fn(
        _close_ctx(workspace, bab, evidence_required=True),
        {"id": task.id, "artifacts": "none"}))
    assert not res.ok and "evidence_required" in res.output
    # ...but an attached artifact IS evidence.
    res = asyncio.run(close.fn(
        _close_ctx(workspace, bab, evidence_required=True),
        {"id": task.id, "artifacts": "proof.txt"}))
    assert res.ok, res.output
    assert tr.get(task.id).status == "done"


# ---------------------------------------------------------------------------
# Dashboard: Work board, task detail, Deliverables, artifact view/download
# ---------------------------------------------------------------------------


def _client(workspace: Paths):
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    return fastapi.TestClient(build_app(workspace), raise_server_exceptions=True)


def _shipped_task(workspace: Paths, ids: dict) -> tuple[str, int]:
    """Create + close a task with a text deliverable; return (task_id, artifact_id)."""
    lov, bab = ids["Lovelace"], ids["Babbage"]
    tr = TaskRegistry(workspace.db_path)
    task = tr.create(title="launch checklist", creator_id=lov, owner_id=bab)
    # bytes, not text: keeps \n literal on Windows so download comparisons hold
    (workspace.workspace_dir(bab) / "notes.txt").write_bytes(
        b"step 1: verify\nstep 2: ship")
    res = asyncio.run(_tool("task.close").fn(
        _close_ctx(workspace, bab), {"id": task.id, "artifacts": "notes.txt"}))
    assert res.ok, res.output
    arts = _store(workspace).list(task_id=task.id)
    assert len(arts) == 1
    return task.id, arts[0].id


def test_work_board_shows_tasks_by_status(workspace: Paths) -> None:
    reg, ids = _seeded(workspace)
    tid, _aid = _shipped_task(workspace, ids)
    TaskRegistry(workspace.db_path).create(
        title="still queued work", creator_id=ids["Lovelace"])

    body = _client(workspace).get("/tasks").text
    assert "launch checklist" in body
    assert "still queued work" in body
    assert "Machine-verified" in body  # stat card renders
    assert f"/task/{tid}" in body


def test_task_detail_lists_deliverables(workspace: Paths) -> None:
    reg, ids = _seeded(workspace)
    tid, aid = _shipped_task(workspace, ids)
    body = _client(workspace).get(f"/task/{tid}").text
    assert "launch checklist" in body
    assert "notes.txt" in body
    assert f"/artifact/{aid}/download" in body
    assert f"/api/v1/tasks/{tid}/artifacts.zip" in body


def test_deliverables_gallery_and_artifact_view(workspace: Paths) -> None:
    reg, ids = _seeded(workspace)
    tid, aid = _shipped_task(workspace, ids)
    client = _client(workspace)

    gallery = client.get("/deliverables").text
    assert "notes.txt" in gallery and "launch checklist" in gallery

    view = client.get(f"/artifact/{aid}").text
    assert "step 1: verify" in view  # text preview inline

    dl = client.get(f"/artifact/{aid}/download")
    assert dl.status_code == 200
    assert dl.content == b"step 1: verify\nstep 2: ship"


def test_task_zip_export(workspace: Paths) -> None:
    reg, ids = _seeded(workspace)
    tid, _aid = _shipped_task(workspace, ids)
    resp = _client(workspace).get(f"/api/v1/tasks/{tid}/artifacts.zip")
    assert resp.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    assert zf.namelist() == ["notes.txt"]
    assert zf.read("notes.txt") == b"step 1: verify\nstep 2: ship"


def test_artifact_endpoints_404(workspace: Paths) -> None:
    _seeded(workspace)
    client = _client(workspace)
    assert client.get("/artifact/9999").status_code == 404
    assert client.get("/artifact/9999/download").status_code == 404
    assert client.get("/api/v1/tasks/tk-none/artifacts.zip").status_code == 404
    assert client.get("/task/tk-none").status_code == 404

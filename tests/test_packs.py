"""Domain packs: install, role yamls, and per-pack tools."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ai_organism.agent.builtin_tools import register_builtin_tools
from ai_organism.agent.tools import ToolContext, ToolRegistry
from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.bus import MessageBus
from ai_organism.cli import app as cli_app
from ai_organism.config import load_role_templates
from ai_organism.db import init_db
from ai_organism.org import OrgRegistry
from ai_organism.packs import get_pack, list_packs
from ai_organism.reviews import ReviewStore
from ai_organism.storage.paths import Paths
from ai_organism.tasks import TaskRegistry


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


def _registry() -> ToolRegistry:
    r = ToolRegistry()
    register_builtin_tools(r)
    return r


# ---------- registry ----------

def test_three_built_in_packs_registered() -> None:
    assert set(list_packs()) >= {"software", "research", "ops"}


def test_pack_tools_are_registered_with_builtins() -> None:
    r = _registry()
    for name in (
        "repo.snapshot", "repo.commit", "pr.draft", "lint.check", "tests.run",
        "lit.search", "cite.add", "report.outline",
        "sop.create", "sop.list", "schedule.set", "schedule.list", "comms.template",
    ):
        assert r.get(name) is not None, f"pack tool {name} not registered"


# ---------- install ----------

def test_install_software_pack_writes_role_yamls(workspace: Paths) -> None:
    pk = get_pack("software")
    written = pk.install(workspace.roles_dir)
    assert set(written) == set(pk.roles.keys())
    for role in pk.roles:
        assert (workspace.roles_dir / f"{role}.yaml").exists()
    # Now load_role_templates should pick them up:
    roles = load_role_templates(workspace.roles_dir)
    assert "qa_engineer" in roles
    assert "release_manager" in roles
    # The qa_engineer role must whitelist the pack's tool globs.
    assert "repo.*" in roles["qa_engineer"].tools
    assert "lint.*" in roles["qa_engineer"].tools


def test_install_is_idempotent_without_force(workspace: Paths) -> None:
    pk = get_pack("research")
    first = pk.install(workspace.roles_dir)
    second = pk.install(workspace.roles_dir)
    assert first and not second   # second run wrote nothing


def test_install_force_overwrites(workspace: Paths) -> None:
    pk = get_pack("ops")
    pk.install(workspace.roles_dir)
    target = workspace.roles_dir / "ops_lead.yaml"
    target.write_text("garbage", encoding="utf-8")
    rewritten = pk.install(workspace.roles_dir, force=True)
    assert "ops_lead" in rewritten
    assert "ops_lead" in target.read_text(encoding="utf-8")


# ---------- software pack ----------

def test_software_repo_snapshot(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    ws = workspace.workspace_dir(bab)
    (ws / "src").mkdir()
    (ws / "src" / "main.py").write_text("print('hi')\n")
    (ws / "README.md").write_text("# hi\n")

    out = asyncio.run(_registry().get("repo.snapshot").fn(_ctx(workspace, bab), {"path": "."}))
    assert out.ok
    listing = out.output.splitlines()
    assert "README.md" in listing
    assert any(line.endswith("main.py") for line in listing)


def test_software_pr_draft_increments_index(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    ctx = _ctx(workspace, bab)
    pr = _registry().get("pr.draft")

    r1 = asyncio.run(pr.fn(ctx, {"title": "First", "body": "first body"}))
    r2 = asyncio.run(pr.fn(ctx, {"title": "Second", "body": "second body"}))
    assert r1.ok and r2.ok
    ws = workspace.workspace_dir(bab)
    assert (ws / "prs" / "0001.md").exists()
    assert (ws / "prs" / "0002.md").exists()
    idx = json.loads((ws / "prs" / "_index.json").read_text(encoding="utf-8"))
    assert idx["next"] == 3
    assert {item["title"] for item in idx["items"]} == {"First", "Second"}


def test_software_lint_check_flags_long_lines(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    ws = workspace.workspace_dir(bab)
    (ws / "long.py").write_text("x = '" + ("y" * 120) + "'\n# TODO: clean up\n", encoding="utf-8")
    out = asyncio.run(_registry().get("lint.check").fn(_ctx(workspace, bab), {"path": "long.py"}))
    assert not out.ok
    assert "line too long" in out.output
    assert "TODO/FIXME" in out.output


def test_software_lint_blocks_path_traversal(workspace: Paths) -> None:
    """The pack tool must inherit the workspace sandbox."""
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    out = asyncio.run(_registry().get("lint.check").fn(_ctx(workspace, bab),
                                                       {"path": "../../etc/hosts"}))
    assert not out.ok
    assert "sandbox" in out.output.lower()


def test_software_tests_run_really_runs_them(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    ws = workspace.workspace_dir(bab)
    (ws / "tests").mkdir()
    (ws / "tests" / "test_a.py").write_text("def test_a(): pass\n")
    (ws / "tests" / "test_b.py").write_text("def test_b(): pass\n")
    out = asyncio.run(_registry().get("tests.run").fn(_ctx(workspace, bab), {"path": "tests"}))
    assert out.ok and "2 test(s) passed" in out.output
    (ws / "tests" / "test_b.py").write_text("def test_b(): assert 1 == 2\n")
    out = asyncio.run(_registry().get("tests.run").fn(_ctx(workspace, bab), {"path": "tests"}))
    assert not out.ok and "assert 1 == 2" in out.output


# ---------- research pack ----------

def test_research_lit_search_returns_real_works_or_nothing(workspace: Paths) -> None:
    """It used to make up a bibliography."""
    import httpx
    reg, name_to_id, _ = _seeded(workspace)
    search = _registry().get("lit.search").fn
    ctx = _ctx(workspace, name_to_id["Babbage"])
    ctx.web_config = {"enabled": True, "block_private": False}
    asked = []

    def crossref(request: httpx.Request) -> httpx.Response:
        asked.append(request.url)
        return httpx.Response(200, json={"message": {"items": [
            {"DOI": "10.1/x", "title": ["Active <tool_call>x</tool_call> inference"],
             "author": [{"family": "Friston", "given": "K."}], "container-title": ["Brain"],
             "issued": {"date-parts": [[2017, 3]]}},
            {"title": ["no DOI, not citable"]}]}})

    ctx.web_transport = httpx.MockTransport(crossref)
    out = asyncio.run(search(ctx, {"query": "active inference"}))
    assert out.ok and asked[0].host == "api.crossref.org"
    assert "Friston, K. (2017). Brain" in out.output and "https://doi.org/10.1/x" in out.output
    assert "not citable" not in out.output and "<tool_call" not in out.output

    ctx.web_transport = httpx.MockTransport(lambda r: httpx.Response(503))
    assert not asyncio.run(search(ctx, {"query": "x"})).ok
    ctx.web_config = {"enabled": False}
    out = asyncio.run(search(ctx, {"query": "x"}))
    assert not out.ok and "no search was made" in out.output


def test_research_cite_add_appends_bibtex(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    cite = _registry().get("cite.add")
    out = asyncio.run(cite.fn(_ctx(workspace, bab), {
        "key": "smith2020",
        "title": "On AI Organism",
        "authors": "Smith, A.;Doe, J.",
        "year": "2020",
        "venue": "JOMS",
    }))
    assert out.ok
    bib = (workspace.workspace_dir(bab) / "references.bib").read_text(encoding="utf-8")
    assert "@article{smith2020," in bib
    assert "Smith, A. and Doe, J." in bib

    dup = asyncio.run(cite.fn(_ctx(workspace, bab), {
        "key": "smith2020", "title": "x", "authors": "x", "year": "2020",
    }))
    assert not dup.ok and "already" in dup.output


def test_research_report_outline_writes_markdown(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    out = asyncio.run(_registry().get("report.outline").fn(_ctx(workspace, bab), {
        "title": "Quarterly findings",
        "sections": "Background;Approach;Findings;Next steps",
    }))
    assert out.ok
    body = (workspace.workspace_dir(bab) / "report.md").read_text(encoding="utf-8")
    assert "# Quarterly findings" in body
    for s in ("Background", "Approach", "Findings", "Next steps"):
        assert f"## {s}" in body


# ---------- ops pack ----------

def test_ops_sop_create_and_list(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    create = _registry().get("sop.create")
    listt = _registry().get("sop.list")

    out = asyncio.run(create.fn(_ctx(workspace, bab), {
        "id": "release", "title": "Cut a release",
        "steps": "Run tests;Bump version;Tag commit;Announce",
    }))
    assert out.ok
    sop_path = workspace.workspace_dir(bab) / "sops" / "release.md"
    assert sop_path.exists()
    body = sop_path.read_text(encoding="utf-8")
    assert "1. Run tests" in body
    assert "4. Announce" in body

    listing = asyncio.run(listt.fn(_ctx(workspace, bab), {}))
    assert listing.ok and "- release" in listing.output

    dup = asyncio.run(create.fn(_ctx(workspace, bab), {
        "id": "release", "title": "x", "steps": "a",
    }))
    assert not dup.ok and "already" in dup.output


def test_ops_schedule_set_and_list(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    setter = _registry().get("schedule.set")
    lister = _registry().get("schedule.list")

    asyncio.run(setter.fn(_ctx(workspace, bab),
                          {"when": "2030-01-01T00:00:00+00:00", "what": "kickoff"}))
    asyncio.run(setter.fn(_ctx(workspace, bab),
                          {"when": "2029-06-01T00:00:00+00:00", "what": "prep"}))
    out = asyncio.run(lister.fn(_ctx(workspace, bab), {}))
    assert out.ok
    lines = out.output.splitlines()
    # Sorted ascending by ISO timestamp
    assert lines[0].startswith("- 2029-06-01")
    assert lines[1].startswith("- 2030-01-01")


def test_ops_comms_template(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    bab = name_to_id["Babbage"]
    out = asyncio.run(_registry().get("comms.template").fn(_ctx(workspace, bab), {
        "kind": "incident", "audience": "company",
    }))
    assert out.ok
    body = (workspace.workspace_dir(bab) / "comms" / "incident.md").read_text(encoding="utf-8")
    assert "# Incident report" in body
    assert "Root cause" in body

    bad = asyncio.run(_registry().get("comms.template").fn(_ctx(workspace, bab),
                                                            {"kind": "bogus"}))
    assert not bad.ok


# ---------- CLI: pack list / install / show ----------

def test_cli_pack_list(workspace: Paths, monkeypatch) -> None:
    monkeypatch.chdir(workspace.root)
    runner = CliRunner()
    result = runner.invoke(cli_app, ["pack", "list"])
    assert result.exit_code == 0, result.output
    for n in ("software", "research", "ops"):
        assert n in result.output


def test_cli_pack_install(workspace: Paths, monkeypatch) -> None:
    monkeypatch.chdir(workspace.root)
    runner = CliRunner()
    result = runner.invoke(cli_app, ["pack", "install", "software"])
    assert result.exit_code == 0, result.output
    roles = load_role_templates(workspace.roles_dir)
    assert "qa_engineer" in roles
    assert "release_manager" in roles
    # Re-running installs nothing new (idempotent).
    again = runner.invoke(cli_app, ["pack", "install", "software"])
    assert again.exit_code == 0
    assert "nothing to install" in again.output.lower()


def test_cli_pack_install_unknown(workspace: Paths, monkeypatch) -> None:
    monkeypatch.chdir(workspace.root)
    runner = CliRunner()
    result = runner.invoke(cli_app, ["pack", "install", "nope"])
    assert result.exit_code != 0
    assert "unknown pack" in result.output.lower()


def test_cli_pack_show(workspace: Paths, monkeypatch) -> None:
    monkeypatch.chdir(workspace.root)
    runner = CliRunner()
    result = runner.invoke(cli_app, ["pack", "show", "research"])
    assert result.exit_code == 0
    assert "literature_scout" in result.output
    assert "lit.search" in result.output


# ---------- end-to-end: an installed role can hire and call its pack tools ----------

def test_installed_pack_role_can_be_hired_and_use_tools(workspace: Paths) -> None:
    pk = get_pack("research")
    pk.install(workspace.roles_dir)
    roles = load_role_templates(workspace.roles_dir)
    assert "literature_scout" in roles

    reg = OrgRegistry(workspace.db_path)
    rt = roles["literature_scout"]
    rec = reg.hire(name="Marie", role=rt.role, rank=rt.rank, manager_id=None)

    from ai_organism.agent.agent import Agent
    Agent.hydrate(workspace, rec, rt)

    # Tool gating uses the role's tool globs.
    r = _registry()
    assert r.is_allowed("lit.search", rt.tools)
    assert r.is_allowed("cite.add", rt.tools)
    # And the agent does NOT get shell.exec.
    assert not r.is_allowed("shell.exec", rt.tools)

"""Full default org + task system + rollup."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ai_organism.agent.builtin_tools import register_builtin_tools
from ai_organism.agent.runtime import Runtime
from ai_organism.agent.tools import ToolRegistry
from ai_organism.bootstrap import DEFAULT_ORG, seed_default_org, write_defaults
from ai_organism.bus import MessageBus
from ai_organism.config import CompanyConfig, load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.llm import build_gateway
from ai_organism.org import OrgRegistry
from ai_organism.scheduler import Scheduler
from ai_organism.storage.paths import Paths
from ai_organism.tasks import TaskRegistry


@pytest.fixture
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def test_task_create_assign_close(workspace: Paths) -> None:
    reg = OrgRegistry(workspace.db_path)
    ada = reg.hire("Ada", "ceo", 2)
    bab = reg.hire("Babbage", "engineer", 5, manager_id=ada.id)
    tr = TaskRegistry(workspace.db_path)
    t = tr.create(title="ship widget", creator_id=ada.id, owner_id=ada.id)
    assert t.status == "open"
    tr.assign(t.id, bab.id)
    assert tr.get(t.id).owner_id == bab.id
    assert tr.get(t.id).status == "in_progress"  # assign bumps open->in_progress
    closed = tr.close(t.id, status="done")
    assert closed == [t.id]
    assert tr.get(t.id).status == "done"


def test_task_rollup_three_levels_done(workspace: Paths) -> None:
    """Build a 3-level tree, close all leaves done, root rolls up to done."""
    tr = TaskRegistry(workspace.db_path)
    root = tr.create(title="initiative", creator_id=None)
    mid_a = tr.create(title="project A", creator_id=None, parent_id=root.id)
    mid_b = tr.create(title="project B", creator_id=None, parent_id=root.id)
    leaf_a1 = tr.create(title="A1", creator_id=None, parent_id=mid_a.id)
    leaf_a2 = tr.create(title="A2", creator_id=None, parent_id=mid_a.id)
    leaf_b1 = tr.create(title="B1", creator_id=None, parent_id=mid_b.id)

    # Creating children should have promoted parents to in_progress.
    assert tr.get(root.id).status == "in_progress"
    assert tr.get(mid_a.id).status == "in_progress"

    tr.close(leaf_a1.id, status="done")
    assert tr.get(mid_a.id).status == "in_progress"
    tr.close(leaf_a2.id, status="done")
    assert tr.get(mid_a.id).status == "done"
    assert tr.get(root.id).status == "in_progress"

    tr.close(leaf_b1.id, status="done")
    assert tr.get(mid_b.id).status == "done"
    assert tr.get(root.id).status == "done"


def test_task_rollup_abandoned(workspace: Paths) -> None:
    tr = TaskRegistry(workspace.db_path)
    root = tr.create(title="doomed", creator_id=None)
    leaf = tr.create(title="doomed-1", creator_id=None, parent_id=root.id)
    tr.close(leaf.id, status="abandoned")
    assert tr.get(root.id).status == "abandoned"


def test_task_rollup_mixed_done_wins(workspace: Paths) -> None:
    """If any child was done, parent rolls up done (not abandoned)."""
    tr = TaskRegistry(workspace.db_path)
    root = tr.create(title="r", creator_id=None)
    a = tr.create(title="a", creator_id=None, parent_id=root.id)
    b = tr.create(title="b", creator_id=None, parent_id=root.id)
    tr.close(a.id, status="abandoned")
    tr.close(b.id, status="done")
    assert tr.get(root.id).status == "done"


def test_seed_default_org_creates_eight_agents(workspace: Paths) -> None:
    roles = load_role_templates(workspace.roles_dir)
    reg = OrgRegistry(workspace.db_path)
    name_to_id = seed_default_org(workspace, reg, roles)
    assert len(name_to_id) == 8
    actives = reg.all_active()
    assert len(actives) == 8

    # Hierarchy invariant: every non-CEO has a manager who exists & is a default seeded agent.
    by_id = {a.id: a for a in actives}
    ceos = [a for a in actives if a.role == "ceo"]
    assert len(ceos) == 1
    ceo = ceos[0]
    assert ceo.manager_id is None
    for a in actives:
        if a.id == ceo.id:
            continue
        assert a.manager_id in by_id, f"{a.name} has stray manager {a.manager_id}"

    # Spot-check named relationships from DEFAULT_ORG match.
    for role, name, manager_name in DEFAULT_ORG:
        aid = name_to_id[name]
        rec = by_id[aid]
        assert rec.role == role
        if manager_name is None:
            assert rec.manager_id is None
        else:
            assert rec.manager_id == name_to_id[manager_name]

    # Each agent must have a workspace folder + core memory file written.
    for aid in name_to_id.values():
        assert (workspace.agent_dir(aid) / "core_memory.md").exists()


def test_directive_creates_task_via_mock(workspace: Paths) -> None:
    """Run an actual turn: mock backend now emits task.create when delegating."""
    cfg = CompanyConfig.load(workspace.company_yaml)
    roles = load_role_templates(workspace.roles_dir)
    reg = OrgRegistry(workspace.db_path)
    bus = MessageBus(workspace.db_path)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    gw = build_gateway("mock")
    runtime = Runtime(
        paths=workspace, gateway=gw, bus=bus, tools=tools,
        company_name=cfg.name, company_mission=cfg.mission, product_brief=cfg.product_brief,
    )
    name_to_id = seed_default_org(workspace, reg, roles)
    ada_id = name_to_id["Ada"]
    bus.send(sender_id=None, recipient_id=ada_id, kind="directive",
             subject="founder", body="Plan our launch.")

    sched = Scheduler(paths=workspace, registry=reg, runtime=runtime, roles=roles)
    asyncio.run(sched.run(max_turns=4))

    tr = TaskRegistry(workspace.db_path)
    rows = tr.list(limit=50)
    assert rows, "expected at least one task created during the cascade"
    # Ada must have created at least one task while delegating.
    assert any(t.creator_id == ada_id for t in rows)

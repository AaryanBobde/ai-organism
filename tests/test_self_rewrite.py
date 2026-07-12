"""Self-rewriting role templates."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from ai_organism.agent.builtin_tools import register_builtin_tools
from ai_organism.agent.tools import ToolContext, ToolRegistry
from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.bus import MessageBus
from ai_organism.config import load_role_templates
from ai_organism.db import SCHEMA_VERSION, _MIGRATIONS, connect, init_db
from ai_organism.memory import EpisodicMemory
from ai_organism.org import OrgRegistry
from ai_organism.org.role_proposals import (
    ProposalError, approve_proposal, create_proposal,
    get_proposal, list_proposals, reject_proposal,
)
from ai_organism.reviews import ReviewStore
from ai_organism.storage.paths import Paths
from ai_organism.tasks import TaskRegistry


@pytest.fixture
def ws(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _seeded(ws: Paths):
    roles = load_role_templates(ws.roles_dir)
    reg = OrgRegistry(ws.db_path)
    seed_default_org(ws, reg, roles)
    role_to_id = {a.role: a.id for a in reg.all_active()}
    return reg, role_to_id


def test_schema_v4_table_present(ws: Paths) -> None:
    with connect(ws.db_path) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        cols = {r[1] for r in c.execute("PRAGMA table_info(role_proposals)")}
    assert {"id", "ts", "agent_id", "role", "new_yaml",
            "rationale", "status"} <= cols


def test_legacy_db_migrates_to_v4(tmp_path: Path) -> None:
    """A v0 DB should catch up to current SCHEMA_VERSION when init_db runs."""
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    # Create empty DB at user_version=0 (no SCHEMA, no migrations).
    import sqlite3
    p.db_path.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(p.db_path).close()
    # Now run init_db: it should apply ALL migrations including v4.
    init_db(p.db_path)
    with connect(p.db_path) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == len(_MIGRATIONS)
        c.execute("SELECT id FROM role_proposals LIMIT 1")  # no error


def _ceo_yaml(ws: Paths) -> tuple[str, dict]:
    role_path = ws.roles_dir / "ceo.yaml"
    raw = role_path.read_text(encoding="utf-8")
    return raw, yaml.safe_load(raw)


def test_create_proposal_and_approve_rewrites_yaml(ws: Paths) -> None:
    reg, name_to_id = _seeded(ws)
    ceo_id = name_to_id["ceo"]
    raw, parsed = _ceo_yaml(ws)
    parsed["mission"] = "Self-rewritten mission for unit test."
    new_yaml = yaml.safe_dump(parsed, sort_keys=False)

    pid = create_proposal(
        db_path=ws.db_path, roles_dir=ws.roles_dir,
        agent_id=ceo_id, role="ceo", new_yaml=new_yaml,
        rationale="want a sharper mission",
    )
    assert pid > 0
    pending = list_proposals(ws.db_path, status="pending")
    assert any(p.id == pid for p in pending)

    approve_proposal(db_path=ws.db_path, roles_dir=ws.roles_dir,
                     proposal_id=pid)
    on_disk = yaml.safe_load((ws.roles_dir / "ceo.yaml").read_text(encoding="utf-8"))
    assert on_disk["mission"] == "Self-rewritten mission for unit test."
    refreshed = get_proposal(ws.db_path, pid)
    assert refreshed.status == "applied"


def test_reject_proposal_leaves_yaml_unchanged(ws: Paths) -> None:
    _seeded(ws)
    raw, parsed = _ceo_yaml(ws)
    parsed["mission"] = "this should never land"
    new_yaml = yaml.safe_dump(parsed, sort_keys=False)
    pid = create_proposal(
        db_path=ws.db_path, roles_dir=ws.roles_dir,
        agent_id=None, role="ceo", new_yaml=new_yaml,
    )
    reject_proposal(db_path=ws.db_path, proposal_id=pid, note="not now")
    after = (ws.roles_dir / "ceo.yaml").read_text(encoding="utf-8")
    assert "this should never land" not in after
    assert get_proposal(ws.db_path, pid).status == "rejected"


def test_rename_or_rerank_is_rejected(ws: Paths) -> None:
    _seeded(ws)
    raw, parsed = _ceo_yaml(ws)
    parsed["role"] = "supreme_leader"  # rename attempt
    new_yaml = yaml.safe_dump(parsed, sort_keys=False)
    with pytest.raises(ProposalError):
        create_proposal(db_path=ws.db_path, roles_dir=ws.roles_dir,
                        agent_id=None, role="ceo", new_yaml=new_yaml)


def test_role_propose_tool_gates_to_own_role(ws: Paths) -> None:
    reg, name_to_id = _seeded(ws)
    ceo_id = name_to_id["ceo"]
    cto_id = name_to_id["cto"]
    raw, parsed = _ceo_yaml(ws)
    parsed["mission"] = "tool-driven rewrite"
    new_yaml = yaml.safe_dump(parsed, sort_keys=False)

    registry = ToolRegistry()
    register_builtin_tools(registry)

    # CTO trying to rewrite CEO's role: must be refused.
    ctx = ToolContext(
        agent_id=cto_id, core_memory=None, episodic=None,
        bus=MessageBus(ws.db_path), tasks=TaskRegistry(ws.db_path),
        reviews=ReviewStore(ws.db_path),
        registry=OrgRegistry(ws.db_path), current_period="P0001",
        paths=ws,
    )
    res = asyncio.run(registry.get("role.propose").fn(
        ctx, {"role": "ceo", "yaml": new_yaml, "rationale": "x"}
    ))
    assert not res.ok and "your own role" in res.output

    # CEO can propose against own role.
    ctx2 = ToolContext(
        agent_id=ceo_id, core_memory=None, episodic=None,
        bus=MessageBus(ws.db_path), tasks=TaskRegistry(ws.db_path),
        reviews=ReviewStore(ws.db_path),
        registry=OrgRegistry(ws.db_path), current_period="P0001",
        paths=ws,
    )
    res2 = asyncio.run(registry.get("role.propose").fn(
        ctx2, {"yaml": new_yaml, "rationale": "x"}
    ))
    assert res2.ok, res2.output
    assert list_proposals(ws.db_path, status="pending")

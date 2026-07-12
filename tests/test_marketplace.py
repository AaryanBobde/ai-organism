"""Memory-inheritance marketplace (estates)."""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.config import load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.memory import EpisodicMemory
from ai_organism.org import OrgRegistry
from ai_organism.org.estates import (
    adopt_estate, get_estate, list_estates, open_estate, seal_estate,
)
from ai_organism.storage.paths import Paths


@pytest.fixture
def ws(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _seeded(ws: Paths, *, marketplace: bool):
    roles = load_role_templates(ws.roles_dir)
    reg = OrgRegistry(ws.db_path, marketplace_enabled=marketplace)
    seed_default_org(ws, reg, roles)
    by_role = {a.role: a.id for a in reg.all_active()}
    return reg, by_role


def _seed_episodic(ws: Paths, agent_id: str) -> None:
    em = EpisodicMemory(ws.agent_dir(agent_id) / "episodic.sqlite")
    em.log(kind="thought", body="I am thinking about the product.", title="t1")
    em.log(kind="tool_call",
           body="message.send to=ada body=hi", title="tool")
    em.log(kind="thought", body="And another deep thought.", title="t2")


def test_archive_with_marketplace_disabled_creates_no_estate(ws: Paths) -> None:
    reg, by_role = _seeded(ws, marketplace=False)
    target = by_role["intern"]
    _seed_episodic(ws, target)
    reg.archive(ws, target, reason="cutbacks")
    assert list_estates(ws.db_path) == []


def test_archive_with_marketplace_enabled_opens_estate(ws: Paths) -> None:
    reg, by_role = _seeded(ws, marketplace=True)
    target = by_role["intern"]
    role = "intern"
    _seed_episodic(ws, target)
    reg.archive(ws, target, reason="cutbacks")

    estates = list_estates(ws.db_path)
    assert len(estates) == 1
    e = estates[0]
    assert e.fired_agent_id == target
    assert e.role == role
    assert e.status == "available"
    assert e.archive_path and Path(e.archive_path).exists()


def test_adopt_full_copies_all_entries_with_prefix(ws: Paths) -> None:
    reg, by_role = _seeded(ws, marketplace=True)
    fired_id = by_role["intern"]
    _seed_episodic(ws, fired_id)
    reg.archive(ws, fired_id, reason="cutbacks")
    estates = list_estates(ws.db_path)
    assert estates
    eid = estates[0].id

    # Hire a successor in the same role.
    successor = reg.hire(name="Successor",
                         role="intern", rank=0,
                         manager_id=by_role.get("engineer"))
    e_after, n = adopt_estate(
        db_path=ws.db_path, paths=ws, estate_id=eid,
        by_agent_id=successor.id, mode="full",
    )
    assert e_after.status == "adopted"
    assert e_after.adopted_by == successor.id
    assert n == 3

    # Verify successor's episodic now has inherited entries with the prefix.
    em = EpisodicMemory(ws.agent_dir(successor.id) / "episodic.sqlite")
    hits = em.search("inherited from", n=10)
    assert len(hits) >= 3
    assert all("[inherited from" in h["body"] for h in hits)


def test_adopt_summary_filters_tool_calls(ws: Paths) -> None:
    reg, by_role = _seeded(ws, marketplace=True)
    fired_id = by_role["intern"]
    _seed_episodic(ws, fired_id)
    reg.archive(ws, fired_id, reason="cutbacks")
    eid = list_estates(ws.db_path)[0].id
    successor = reg.hire(name="Heir2", role="intern", rank=0,
                         manager_id=by_role.get("engineer"))
    _, n = adopt_estate(
        db_path=ws.db_path, paths=ws, estate_id=eid,
        by_agent_id=successor.id, mode="summary",
    )
    # summary mode skips kind='tool_call' entries; only the 2 thoughts copied.
    assert n == 2


def test_double_adopt_is_rejected(ws: Paths) -> None:
    reg, by_role = _seeded(ws, marketplace=True)
    fired_id = by_role["intern"]
    _seed_episodic(ws, fired_id)
    reg.archive(ws, fired_id, reason="x")
    eid = list_estates(ws.db_path)[0].id
    s1 = reg.hire(name="A1", role="intern", rank=0,
                  manager_id=by_role.get("engineer"))
    adopt_estate(db_path=ws.db_path, paths=ws, estate_id=eid,
                 by_agent_id=s1.id, mode="full")
    s2 = reg.hire(name="A2", role="intern", rank=0,
                  manager_id=by_role.get("engineer"))
    with pytest.raises(ValueError):
        adopt_estate(db_path=ws.db_path, paths=ws, estate_id=eid,
                     by_agent_id=s2.id, mode="full")


def test_seal_blocks_adoption(ws: Paths) -> None:
    reg, by_role = _seeded(ws, marketplace=True)
    fired_id = by_role["intern"]
    _seed_episodic(ws, fired_id)
    reg.archive(ws, fired_id, reason="x")
    eid = list_estates(ws.db_path)[0].id
    seal_estate(db_path=ws.db_path, estate_id=eid, reason="too sensitive")
    s = reg.hire(name="A3", role="intern", rank=0,
                 manager_id=by_role.get("engineer"))
    with pytest.raises(ValueError):
        adopt_estate(db_path=ws.db_path, paths=ws, estate_id=eid,
                     by_agent_id=s.id)

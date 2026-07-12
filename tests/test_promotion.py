"""Promotion / demotion / firing / hiring + auditor."""
from __future__ import annotations

from pathlib import Path

import pytest

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.config import load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.org import OrgRegistry
from ai_organism.org.audit import Auditor
from ai_organism.org.promotion import PromotionEngine
from ai_organism.reviews import KPICollector, ReviewStore
from ai_organism.storage.paths import Paths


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


def _set_composite(ws: Paths, agent_id: str, period: str, value: float) -> None:
    KPICollector(ws.db_path).upsert(
        agent_id=agent_id, period=period, metric="composite", value=value
    )


# ---------- demotion / firing ----------

def test_demote_below_t1(workspace: Paths) -> None:
    reg, name_to_id, roles = _seeded(workspace)
    eng = PromotionEngine(paths=workspace, registry=reg, role_templates=roles)
    bab = name_to_id["Babbage"]   # engineer
    _set_composite(workspace, bab, "P0001", 0.25)
    res = eng.apply("P0001")

    actions = [a for a in res.actions if a.agent_id == bab]
    assert len(actions) == 1
    assert actions[0].kind == "demote"

    rec = reg.get(bab)
    assert rec is not None and rec.role == "intern" and rec.rank == 6


def test_strike_then_fire_after_two_periods(workspace: Paths) -> None:
    reg, name_to_id, roles = _seeded(workspace)
    eng = PromotionEngine(paths=workspace, registry=reg, role_templates=roles)
    bell = name_to_id["Bell"]  # intern → no demotion target → fire path on T1
    # but to test "two consecutive strikes → fire", use < T2_FIRE both times.
    _set_composite(workspace, bell, "P0001", 0.10)
    res1 = eng.apply("P0001")
    kinds1 = [a.kind for a in res1.actions if a.agent_id == bell]
    assert kinds1 == ["strike"], kinds1
    assert reg.get(bell).status == "active"

    # Second period: another sub-T2 score → fire.
    _set_composite(workspace, bell, "P0002", 0.10)
    res2 = eng.apply("P0002")
    kinds2 = [a.kind for a in res2.actions if a.agent_id == bell]
    assert kinds2 == ["fire"], kinds2
    assert reg.get(bell).status == "fired"


def test_fire_archives_memory_dir(workspace: Paths) -> None:
    reg, name_to_id, roles = _seeded(workspace)
    eng = PromotionEngine(paths=workspace, registry=reg, role_templates=roles)
    bell = name_to_id["Bell"]
    bell_dir = workspace.agent_dir(bell)
    assert bell_dir.exists() and (bell_dir / "core_memory.md").exists()

    # Two strikes -> fire path.
    _set_composite(workspace, bell, "P0001", 0.05)
    eng.apply("P0001")
    _set_composite(workspace, bell, "P0002", 0.05)
    eng.apply("P0002")

    archive = workspace.data_dir / "archive" / bell
    assert archive.exists() and (archive / "core_memory.md").exists()
    assert not bell_dir.exists()


def test_fire_opens_vacancy_and_reassigns_reports(workspace: Paths) -> None:
    reg, name_to_id, roles = _seeded(workspace)
    eng = PromotionEngine(paths=workspace, registry=reg, role_templates=roles)
    babbage = name_to_id["Babbage"]   # engineer; manages Bell (intern)
    lovelace = name_to_id["Lovelace"]  # Babbage's manager
    bell = name_to_id["Bell"]

    # An engineer's demotion target is intern; we want fire instead, so force
    # two strike periods at < T2.
    _set_composite(workspace, babbage, "P0001", 0.05)
    eng.apply("P0001")
    _set_composite(workspace, babbage, "P0002", 0.05)
    res = eng.apply("P0002")

    fire_actions = [a for a in res.actions if a.kind == "fire" and a.agent_id == babbage]
    assert fire_actions, "expected a fire action"
    assert fire_actions[0].vacancy_id is not None

    # Bell's manager has been reassigned up to Lovelace.
    bell_rec = reg.get(bell)
    assert bell_rec is not None and bell_rec.manager_id == lovelace

    # A vacancy row exists for engineer/Lovelace.
    vacs = reg.list_vacancies(open_only=True)
    assert any(v.role == "engineer" and v.manager_id == lovelace for v in vacs)


# ---------- promotion ----------

def test_promotion_fills_existing_vacancy(workspace: Paths) -> None:
    reg, name_to_id, roles = _seeded(workspace)
    eng = PromotionEngine(paths=workspace, registry=reg, role_templates=roles)

    # Open a senior_engineer vacancy under Lovelace.
    lov = name_to_id["Lovelace"]
    vid = reg.open_vacancy(role="senior_engineer", rank=4, manager_id=lov, reason="growth")

    # Babbage is a strong performer.
    bab = name_to_id["Babbage"]
    _set_composite(workspace, bab, "P0001", 0.90)
    res = eng.apply("P0001")

    promote_actions = [a for a in res.actions if a.kind == "promote" and a.agent_id == bab]
    assert len(promote_actions) == 1
    assert promote_actions[0].vacancy_id == vid

    rec = reg.get(bab)
    assert rec is not None and rec.role == "senior_engineer" and rec.rank == 4
    assert rec.manager_id == lov

    # Vacancy is filled.
    assert not any(v.id == vid for v in reg.list_vacancies(open_only=True))


def test_no_promotion_without_vacancy(workspace: Paths) -> None:
    reg, name_to_id, roles = _seeded(workspace)
    eng = PromotionEngine(paths=workspace, registry=reg, role_templates=roles)
    bab = name_to_id["Babbage"]
    _set_composite(workspace, bab, "P0001", 0.95)
    res = eng.apply("P0001")
    promote_actions = [a for a in res.actions if a.kind == "promote"]
    assert promote_actions == []
    rec = reg.get(bab)
    assert rec is not None and rec.role == "engineer"  # unchanged


# ---------- regeneration ----------

def test_org_regenerates_after_fire(workspace: Paths) -> None:
    reg, name_to_id, roles = _seeded(workspace)
    eng = PromotionEngine(paths=workspace, registry=reg, role_templates=roles)
    bab = name_to_id["Babbage"]

    _set_composite(workspace, bab, "P0001", 0.05)
    eng.apply("P0001")
    _set_composite(workspace, bab, "P0002", 0.05)
    eng.apply("P0002")
    assert reg.list_vacancies(open_only=True), "fire should open a vacancy"

    filled = eng.fill_open_vacancies()
    assert len(filled) == 1
    new_id = filled[0][1]
    new_rec = reg.get(new_id)
    assert new_rec is not None and new_rec.role == "engineer" and new_rec.status == "active"
    assert (workspace.agent_dir(new_id) / "core_memory.md").exists()
    assert reg.list_vacancies(open_only=True) == []


# ---------- auditor ----------

def test_auditor_flags_collusive_pair(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    rs = ReviewStore(workspace.db_path)
    hopper = name_to_id["Hopper"]
    knuth = name_to_id["Knuth"]

    # Three peer reviews, all giving high marks. Mimic what the peer-review
    # tool does: store blinded review row + audit_log mapping.
    for period in ("P0001", "P0002", "P0003"):
        rid = rs.record(
            reviewer_id=None, reviewee_id=knuth, period=period,
            kind="peer", score=0.9,
        )
        with connect(workspace.db_path) as c:
            c.execute(
                "INSERT INTO audit_log (ts, actor_id, event, detail) VALUES "
                "(strftime('%Y-%m-%dT%H:%M:%fZ','now'), ?, 'review.peer.blinded', ?)",
                (hopper, f"review_id={rid} reviewee={knuth} period={period}"),
            )

    flags = Auditor(workspace.db_path).scan_peer_collusion()
    assert len(flags) == 1
    f = flags[0]
    assert f.reviewer_id == hopper and f.reviewee_id == knuth
    assert f.direction == "high" and f.count == 3 and f.avg_score == pytest.approx(0.9)

    # Audit_log row recorded.
    with connect(workspace.db_path) as c:
        rows = c.execute(
            "SELECT actor_id FROM audit_log WHERE event='audit.flag.collusion'"
        ).fetchall()
    assert any(r["actor_id"] == hopper for r in rows)


def test_auditor_clean_history_no_flags(workspace: Paths) -> None:
    reg, name_to_id, _ = _seeded(workspace)
    rs = ReviewStore(workspace.db_path)
    hopper = name_to_id["Hopper"]
    knuth = name_to_id["Knuth"]
    # Two peer reviews with mid-range scores → below count threshold + not extreme.
    for period, score in (("P0001", 0.5), ("P0002", 0.6)):
        rid = rs.record(
            reviewer_id=None, reviewee_id=knuth, period=period, kind="peer", score=score
        )
        with connect(workspace.db_path) as c:
            c.execute(
                "INSERT INTO audit_log (ts, actor_id, event, detail) VALUES "
                "(strftime('%Y-%m-%dT%H:%M:%fZ','now'), ?, 'review.peer.blinded', ?)",
                (hopper, f"review_id={rid} reviewee={knuth} period={period}"),
            )
    assert Auditor(workspace.db_path).scan_peer_collusion() == []

"""Self-rewriting role templates (Founder-approved).

An agent (with `can_propose_promotion=True` authority, or the auditor) can
propose a *replacement* yaml for its own role. The proposal is parked in the
`role_proposals` table with `status='pending'`. The Founder reviews via CLI or
the web dashboard and approves or rejects. On approval, the role yaml on disk
is rewritten atomically and the row flipped to `status='applied'`.

Safety rails (enforced in `apply_proposal`):
  * The proposal MUST validate as a `RoleTemplate`.
  * The proposal MUST keep `role` and `rank` identical to the existing
    template — renames go through `set_role`; rank changes go through the
    promotion engine. We refuse to bake those into a self-rewrite.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

import yaml

from ..config import RoleTemplate
from ..db import connect
from ..util import now_iso, transaction, write_audit


@dataclass
class RoleProposal:
    id: int
    ts: str
    agent_id: str | None
    role: str
    new_yaml: str
    rationale: str | None
    status: str
    decided_ts: str | None
    decided_by: str | None
    decision_note: str | None


class ProposalError(ValueError):
    """Raised when a proposal violates the safety rails."""


def _parse_and_validate(new_yaml: str, expected_role: str, expected_rank: int) -> RoleTemplate:
    try:
        data = yaml.safe_load(new_yaml) or {}
    except yaml.YAMLError as e:
        raise ProposalError(f"yaml parse failed: {e}") from e
    if not isinstance(data, dict):
        raise ProposalError("proposal yaml must be a mapping at the top level")
    try:
        rt = RoleTemplate.model_validate(data)
    except Exception as e:  # pydantic.ValidationError, etc.
        raise ProposalError(f"role template invalid: {e}") from e
    if rt.role != expected_role:
        raise ProposalError(
            f"proposal changes role name ({expected_role!r} -> {rt.role!r}); "
            "renames are not allowed via self-rewrite"
        )
    if rt.rank != expected_rank:
        raise ProposalError(
            f"proposal changes rank ({expected_rank} -> {rt.rank}); "
            "rank changes go through the promotion engine"
        )
    return rt


def create_proposal(
    *,
    db_path: Path,
    roles_dir: Path,
    agent_id: str | None,
    role: str,
    new_yaml: str,
    rationale: str | None = None,
) -> int:
    """Validate the proposal against the existing role yaml, then park it."""
    role_path = roles_dir / f"{role}.yaml"
    if not role_path.exists():
        raise ProposalError(f"no role yaml on disk for {role!r} at {role_path}")
    existing = yaml.safe_load(role_path.read_text(encoding="utf-8")) or {}
    expected_role = existing.get("role", role)
    expected_rank = int(existing.get("rank", 0))
    _parse_and_validate(new_yaml, expected_role, expected_rank)

    with connect(db_path) as c:
        with transaction(c):
            cur = c.execute(
                "INSERT INTO role_proposals (ts, agent_id, role, new_yaml, rationale, status) "
                "VALUES (?, ?, ?, ?, ?, 'pending')",
                (now_iso(), agent_id, role, new_yaml, rationale),
            )
            pid = int(cur.lastrowid or 0)
            write_audit(
                c, event="role.proposal.created", actor_id=agent_id,
                payload={"proposal_id": pid, "role": role,
                         "rationale": (rationale or "")[:200]},
            )
    return pid


def list_proposals(db_path: Path, *, status: str | None = None,
                   limit: int = 50) -> list[RoleProposal]:
    sql = "SELECT * FROM role_proposals"
    params: tuple = ()
    if status:
        sql += " WHERE status=?"
        params = (status,)
    sql += " ORDER BY id DESC LIMIT ?"
    with connect(db_path) as c:
        rows = c.execute(sql, (*params, limit)).fetchall()
    return [RoleProposal(**dict(r)) for r in rows]


def get_proposal(db_path: Path, proposal_id: int) -> RoleProposal | None:
    with connect(db_path) as c:
        row = c.execute(
            "SELECT * FROM role_proposals WHERE id=?", (proposal_id,)
        ).fetchone()
    return RoleProposal(**dict(row)) if row else None


def reject_proposal(
    *, db_path: Path, proposal_id: int, decided_by: str = "founder", note: str = ""
) -> RoleProposal:
    p = get_proposal(db_path, proposal_id)
    if p is None:
        raise ProposalError(f"no such proposal: {proposal_id}")
    if p.status != "pending":
        raise ProposalError(f"proposal {proposal_id} is {p.status}, not pending")
    with connect(db_path) as c:
        with transaction(c):
            c.execute(
                "UPDATE role_proposals SET status='rejected', "
                "decided_ts=?, decided_by=?, decision_note=? WHERE id=?",
                (now_iso(), decided_by, note or None, proposal_id),
            )
            write_audit(
                c, event="role.proposal.decided", actor_id=decided_by,
                payload={"proposal_id": proposal_id, "decision": "rejected",
                         "role": p.role, "note": (note or "")[:200]},
            )
    refreshed = get_proposal(db_path, proposal_id)
    assert refreshed is not None
    return refreshed


def _atomic_write(path: Path, text: str) -> None:
    """Replace a file atomically (temp + os.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def approve_proposal(
    *,
    db_path: Path,
    roles_dir: Path,
    proposal_id: int,
    decided_by: str = "founder",
    note: str = "",
) -> RoleProposal:
    """Re-validate and atomically apply a pending proposal."""
    p = get_proposal(db_path, proposal_id)
    if p is None:
        raise ProposalError(f"no such proposal: {proposal_id}")
    if p.status != "pending":
        raise ProposalError(f"proposal {proposal_id} is {p.status}, not pending")
    role_path = roles_dir / f"{p.role}.yaml"
    if not role_path.exists():
        raise ProposalError(f"role yaml vanished from disk: {role_path}")
    existing = yaml.safe_load(role_path.read_text(encoding="utf-8")) or {}
    expected_role = existing.get("role", p.role)
    expected_rank = int(existing.get("rank", 0))
    # Re-validate at apply time in case a different proposal already mutated rank.
    _parse_and_validate(p.new_yaml, expected_role, expected_rank)

    _atomic_write(role_path, p.new_yaml)
    with connect(db_path) as c:
        with transaction(c):
            c.execute(
                "UPDATE role_proposals SET status='applied', "
                "decided_ts=?, decided_by=?, decision_note=? WHERE id=?",
                (now_iso(), decided_by, note or None, proposal_id),
            )
            write_audit(
                c, event="role.proposal.decided", actor_id=decided_by,
                payload={"proposal_id": proposal_id, "decision": "applied",
                         "role": p.role, "note": (note or "")[:200]},
            )
            write_audit(
                c, event="role.proposal.applied", actor_id=decided_by,
                payload={"proposal_id": proposal_id, "role": p.role,
                         "path": str(role_path)},
            )
    refreshed = get_proposal(db_path, proposal_id)
    assert refreshed is not None
    return refreshed

"""RBAC predicates over RoleTemplate.authority + agent registry.

This module is the enforcement layer for the authority block in role yaml.
`Authority.can_assign_to`, `Authority.can_hire`, and `Authority.can_fire`
are declared on every role; without enforcement here, any
agent could call `task.assign` to anyone. We now consult these predicates
from the runtime tools that mutate the org chart.

Design notes:
  * Founder (no actor_id) is unconditionally allowed (Founder bypass).
  * Role yamls specify `authority.can_assign_to: ["*"]` for the CEO and
    narrower lists like `["engineer", "scientist"]` for managers. Empty list
    means "no one but yourself".
  * Tasks have an additional rule: the *creator* and the *current owner* may
    always assign / close their own task without authority::can_assign_to —
    this preserves the "delegate down then manage up" pattern in tests.
  * Manager-of-target shortcut: a manager may always assign a task to a
    direct report, regardless of role glob, because that's literally the
    point of being a manager.

All predicates take (registry, role_template, ...) so they can be unit
tested in isolation. They never write — they only return bool + reason.
"""
from __future__ import annotations

import fnmatch
from dataclasses import dataclass

from ..config import RoleTemplate
from .registry import AgentRecord, OrgRegistry


@dataclass
class AuthzDecision:
    allowed: bool
    reason: str = ""


_FOUNDER_DECISION = AuthzDecision(True, "founder")


def _role_for(reg: OrgRegistry, agent_id: str | None) -> AgentRecord | None:
    if not agent_id:
        return None
    return reg.get(agent_id)


def _role_glob_match(globs: list[str], target_role: str) -> bool:
    if not globs:
        return False
    return any(fnmatch.fnmatchcase(target_role, g) for g in globs)


def is_manager_of(reg: OrgRegistry, manager_id: str, target_id: str) -> bool:
    """True iff `target_id` (transitively) reports to `manager_id`."""
    seen: set[str] = set()
    cur = reg.get(target_id)
    while cur is not None and cur.manager_id and cur.manager_id not in seen:
        seen.add(cur.manager_id)
        if cur.manager_id == manager_id:
            return True
        cur = reg.get(cur.manager_id)
    return False


def can_assign_task(
    *,
    reg: OrgRegistry,
    actor_id: str | None,
    actor_role: RoleTemplate | None,
    target_agent_id: str,
    task_creator_id: str | None,
    task_owner_id: str | None,
) -> AuthzDecision:
    if actor_id is None:
        return _FOUNDER_DECISION
    if actor_id == target_agent_id:
        return AuthzDecision(True, "self-assign")
    if actor_id == task_creator_id or actor_id == task_owner_id:
        return AuthzDecision(True, "task creator/owner")
    if is_manager_of(reg, actor_id, target_agent_id):
        return AuthzDecision(True, "manager-of-target")
    target = reg.get(target_agent_id)
    if target is None:
        return AuthzDecision(False, f"unknown target {target_agent_id}")
    if actor_role is not None and _role_glob_match(
        actor_role.authority.can_assign_to, target.role
    ):
        return AuthzDecision(True, f"role glob matched {target.role}")
    return AuthzDecision(
        False,
        f"not authorized to assign to role={target.role}",
    )


def can_close_task(
    *,
    reg: OrgRegistry,
    actor_id: str | None,
    actor_role: RoleTemplate | None,
    task_creator_id: str | None,
    task_owner_id: str | None,
) -> AuthzDecision:
    if actor_id is None:
        return _FOUNDER_DECISION
    if actor_id in (task_creator_id, task_owner_id):
        return AuthzDecision(True, "creator/owner")
    if task_owner_id and is_manager_of(reg, actor_id, task_owner_id):
        return AuthzDecision(True, "manager-of-owner")
    return AuthzDecision(False, "must be creator, owner, or manager-of-owner")


def can_hire(role: RoleTemplate | None) -> AuthzDecision:
    if role is None:
        return _FOUNDER_DECISION
    if role.authority.can_hire:
        return AuthzDecision(True, "authority.can_hire")
    return AuthzDecision(False, "role lacks authority.can_hire")


def can_fire(
    *,
    reg: OrgRegistry,
    actor_id: str | None,
    actor_role: RoleTemplate | None,
    target_agent_id: str,
) -> AuthzDecision:
    if actor_id is None:
        return _FOUNDER_DECISION
    if actor_role is None or not actor_role.authority.can_fire:
        return AuthzDecision(False, "role lacks authority.can_fire")
    if not is_manager_of(reg, actor_id, target_agent_id):
        return AuthzDecision(False, "may only fire indirect/direct reports")
    return AuthzDecision(True, "manager-of-target + can_fire")

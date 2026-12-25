"""Default config files written by `ai-organism init` + default org seed."""
from __future__ import annotations

from pathlib import Path

DEFAULT_COMPANY_YAML = """\
name: "AI Organism Co."
mission: "Build whatever the Founder asks, well, with minimal supervision."
product_brief: |
  Domain-agnostic. The Founder will issue directives. Default behavior:
  research thoroughly, propose a plan, get human sign-off on big swings, then build.
review_period_turns: 50
# Connect an AI provider in the dashboard (Settings or the /welcome guide);
# this stays empty unless you want a hard-coded fallback provider id.
default_backend: ""
data_dir: "data"

# --- What agents may do on this machine (see SECURITY.md) ---
# Agents run these programs in their workspace without asking, so that they can
# test what they build. Anything else waits for your approval. Set to [] to
# approve every command, or shell_tools_enabled: false to allow none.
shell_tools_enabled: true
shell_auto_approve: [python, python3, pytest, node]
hitl_enabled: true
jobs_enabled: true
federation_hmac_required: false

# --- How agents are judged ---
# Finished work needs evidence, and nobody is promoted or fired on one signal
# or on fewer than three finished tasks.
evidence_required: true
allow_self_grading: false
min_composite_components: 2
min_outcome_tasks: 3
# Agents carry an evolving role doctrine; replacements are bred from the best.
organism_enabled: true
"""

# Every role gets memory.* + message.* + task.*. Higher ranks also get founder.escalate.
DEFAULT_ROLES: dict[str, str] = {
    "founder": """\
role: founder
rank: 1
system_prompt_template: prompts/base.j2
description: "The human at the top. Not an agent — listed for completeness."
authority:
  can_assign_to: ["ceo"]
  can_review: ["ceo"]
  can_propose_promotion: true
  can_hire: true
  can_fire: true
  budget_tokens_per_day: 0
tools: []
kpis: []
""",
    "ceo": """\
role: ceo
rank: 2
system_prompt_template: prompts/base.j2
description: "Translates Founder directives into company-wide initiatives."
authority:
  can_assign_to: ["cto", "coo", "cmo"]
  can_review: ["cto", "coo", "cmo"]
  can_propose_promotion: true
  can_hire: true
  can_fire: true
  budget_tokens_per_day: 300000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
  - "founder.escalate"
  - "founder.reply"
  - "role.propose"
  - "federation.*"
  - "habitat.*"
kpis: [outcomes, manager_review, reports_growth]
""",
    "cto": """\
role: cto
rank: 3
system_prompt_template: prompts/base.j2
description: "Owns technical strategy and engineering output."
authority:
  can_assign_to: ["engineering_manager", "research_lead"]
  can_review: ["engineering_manager", "research_lead"]
  can_propose_promotion: true
  can_hire: true
  can_fire: false
  budget_tokens_per_day: 250000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
  - "founder.escalate"
  - "founder.reply"
  - "role.propose"
  - "federation.*"
  - "web.*"
  - "repo.*"
  - "pr.*"
  - "habitat.*"
kpis: [outcomes, manager_review, reports_growth]
""",
    "coo": """\
role: coo
rank: 3
system_prompt_template: prompts/base.j2
description: "Owns operations and execution discipline."
authority:
  can_assign_to: ["operations_specialist"]
  can_review: ["operations_specialist"]
  can_propose_promotion: true
  budget_tokens_per_day: 200000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
  - "founder.escalate"
  - "founder.reply"
  - "role.propose"
  - "federation.*"
kpis: [outcomes, manager_review, reports_growth]
""",
    "cmo": """\
role: cmo
rank: 3
system_prompt_template: prompts/base.j2
description: "Owns marketing and growth."
authority:
  can_assign_to: ["marketer"]
  can_review: ["marketer"]
  can_propose_promotion: true
  budget_tokens_per_day: 200000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
  - "founder.escalate"
  - "founder.reply"
  - "role.propose"
  - "web.*"
kpis: [outcomes, manager_review, reports_growth]
""",
    "engineering_manager": """\
role: engineering_manager
rank: 3
system_prompt_template: prompts/base.j2
description: "Turns engineering goals into tasks and reviews what comes back."
authority:
  can_assign_to: ["senior_engineer", "engineer", "intern"]
  can_review: ["senior_engineer", "engineer", "intern"]
  can_propose_promotion: true
  budget_tokens_per_day: 200000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
  - "role.propose"
  - "repo.*"
  - "pr.*"
  - "habitat.*"
kpis: [outcomes, reports_growth]
""",
    "research_lead": """\
role: research_lead
rank: 4
system_prompt_template: prompts/base.j2
description: "Owns research questions and whether answers are supported."
authority:
  can_assign_to: ["researcher"]
  can_review: ["researcher"]
  can_propose_promotion: true
  budget_tokens_per_day: 200000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
  - "role.propose"
  - "web.*"
kpis: [outcomes, reports_growth, peer_review]
""",
    "researcher": """\
role: researcher
rank: 5
system_prompt_template: prompts/base.j2
description: "Answers questions with sources."
authority:
  budget_tokens_per_day: 150000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
  - "web.*"
kpis: [outcomes, peer_review, manager_review]
""",
    "senior_engineer": """\
role: senior_engineer
rank: 4
system_prompt_template: prompts/base.j2
description: "Builds and tests software end to end."
authority:
  can_assign_to: ["engineer", "intern"]
  can_review: ["engineer", "intern"]
  budget_tokens_per_day: 200000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
  - "fs.*"
  - "tests.*"
  - "shell.exec"
  - "web.*"
  - "repo.*"
  - "pr.*"
  - "habitat.*"
kpis: [outcomes, peer_review, manager_review]
""",
    "engineer": """\
role: engineer
rank: 5
system_prompt_template: prompts/base.j2
description: "Builds and tests software."
authority:
  can_assign_to: ["intern"]
  can_review: ["intern"]
  budget_tokens_per_day: 150000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
  - "fs.*"
  - "tests.*"
  - "shell.exec"
  - "web.*"
  - "repo.*"
  - "pr.*"
  - "habitat.*"
kpis: [outcomes, peer_review, manager_review]
""",
    "operations_specialist": """\
role: operations_specialist
rank: 5
system_prompt_template: prompts/base.j2
description: "Writes procedures and keeps recurring work on schedule."
authority:
  budget_tokens_per_day: 150000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
kpis: [outcomes, manager_review]
""",
    "marketer": """\
role: marketer
rank: 5
system_prompt_template: prompts/base.j2
description: "Writes copy for a specific reader."
authority:
  budget_tokens_per_day: 150000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
  - "web.*"
kpis: [outcomes, manager_review]
""",
    "intern": """\
role: intern
rank: 6
system_prompt_template: prompts/base.j2
description: "Takes small, well-defined pieces of work."
authority:
  budget_tokens_per_day: 80000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
  - "fs.*"
  - "tests.*"
  - "web.*"
  - "repo.*"
  - "habitat.*"
kpis: [outcomes, manager_review]
""",
    "auditor": """\
role: auditor
rank: 2
system_prompt_template: prompts/base.j2
description: "Anti-collusion watchdog. Reads the audit log and flags suspicious review patterns."
authority:
  can_review: []
  can_propose_promotion: false
  budget_tokens_per_day: 100000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
kpis: [outcomes]
""",
}


# (role, name, manager-name-or-None) for the default seeded org.
DEFAULT_ORG: list[tuple[str, str, str | None]] = [
    ("ceo",                 "Ada",       None),
    ("cto",                 "Hopper",    "Ada"),
    ("coo",                 "Knuth",     "Ada"),
    ("engineering_manager", "Lovelace",  "Hopper"),
    ("research_lead",       "Dijkstra",  "Hopper"),
    ("senior_engineer",     "Turing",    "Lovelace"),
    ("engineer",            "Babbage",   "Lovelace"),
    ("intern",              "Bell",      "Babbage"),
]


def write_defaults(roles_dir: Path, company_yaml: Path, prompts_dir: Path) -> None:
    if not company_yaml.exists():
        company_yaml.write_text(DEFAULT_COMPANY_YAML, encoding="utf-8")
    for role, text in DEFAULT_ROLES.items():
        f = roles_dir / f"{role}.yaml"
        if not f.exists():
            f.write_text(text, encoding="utf-8")
    base_prompt = prompts_dir / "base.j2"
    if not base_prompt.exists():
        base_prompt.write_text(
            "{# Default base prompt is rendered programmatically by ai_organism.agent.runtime. #}\n",
            encoding="utf-8",
        )


def sync_default_role_tools(roles_dir: Path) -> list[str]:
    """Merge missing default tool grants into stale default role files.

    A company created by an older release keeps its original role yamls, so
    tools added to the shipped defaults later (repo.*, web.*, …) never reach
    its agents — enabling the GitHub habitat then fails with "permission
    denied" and no obvious cause. For each role file whose name matches a
    shipped default, append whatever default tool grants it is missing.
    Custom roles (names not in DEFAULT_ROLES) are never touched, and no
    existing grant is ever removed. Returns the roles that were updated.
    """
    import yaml
    updated: list[str] = []
    for role, text in DEFAULT_ROLES.items():
        f = roles_dir / f"{role}.yaml"
        if not f.exists():
            continue
        try:
            current = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
            default_tools = (yaml.safe_load(text) or {}).get("tools") or []
        except Exception:
            continue
        tools = list(current.get("tools") or [])
        missing = [t for t in default_tools if t not in tools]
        if not missing:
            continue
        current["tools"] = tools + missing
        f.write_text(yaml.safe_dump(current, sort_keys=False, allow_unicode=True),
                     encoding="utf-8")
        updated.append(role)
    return updated


def seed_default_org(paths, registry, role_templates) -> dict[str, str]:
    """Hire the 8-agent default org. Returns name -> agent_id."""
    from .agent.agent import Agent  # local import to avoid cycles

    name_to_id: dict[str, str] = {}
    for role, name, manager_name in DEFAULT_ORG:
        if role not in role_templates:
            raise ValueError(f"role template missing: {role}")
        rt = role_templates[role]
        manager_id = name_to_id.get(manager_name) if manager_name else None
        rec = registry.hire(name=name, role=rt.role, rank=rt.rank, manager_id=manager_id)
        Agent.hydrate(paths, rec, rt)
        name_to_id[name] = rec.id
    return name_to_id


def seed_genesis_genomes(paths, role_templates) -> int:
    """Create a generation-0 canonical genome for every known role.

    Idempotent: roles that already have a canonical genome are skipped.
    Returns the count of newly created genesis genomes.
    """
    from .organism.genome import GenomeStore
    store = GenomeStore(paths.db_path)
    created = 0
    for role, rt in role_templates.items():
        if store.canonical(role) is None:
            focus = (rt.description or "").strip() or f"Excel as a {role}."
            store.seed_genesis(role, focus=focus)
            created += 1
    return created

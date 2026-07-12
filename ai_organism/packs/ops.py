"""Ops pack — SOPs, scheduling, comms templates."""
from __future__ import annotations

from ..agent.tools import Tool, ToolContext, ToolResult
from ..util import now_iso
from ._common import append_jsonl, pack_path, read_jsonl
from . import register_pack
from .core import Pack  # type: ignore


async def _sop_create(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    sop_id = args.get("id") or args.get("_pos", "")
    title = args.get("title", "Untitled SOP")
    steps = [s.strip() for s in (args.get("steps") or "").split(";") if s.strip()]
    if not sop_id or not steps:
        return ToolResult(False, "need id=<slug>, title=..., steps=step1;step2;...")
    target, err = pack_path(ctx, f"sops/{sop_id}.md")
    if err:
        return err
    if target.exists():
        return ToolResult(False, f"SOP '{sop_id}' already exists")
    target.parent.mkdir(parents=True, exist_ok=True)
    body = [f"# SOP {sop_id}: {title}\n", f"_Owner: {ctx.agent_id}_  _Created: {now_iso()}_\n\n"]
    for i, step in enumerate(steps, start=1):
        body.append(f"{i}. {step}\n")
    target.write_text("".join(body), encoding="utf-8")
    return ToolResult(True, f"wrote SOP {sop_id} ({len(steps)} steps) -> sops/{sop_id}.md")


async def _sop_list(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    target, err = pack_path(ctx, "sops")
    if err:
        return err
    if target is None or not target.exists():
        return ToolResult(True, "(no SOPs)")
    items = sorted(p.stem for p in target.glob("*.md"))
    if not items:
        return ToolResult(True, "(no SOPs)")
    return ToolResult(True, "\n".join(f"- {sid}" for sid in items))


async def _schedule_set(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    when = args.get("when")
    what = args.get("what") or args.get("_pos", "")
    if not when or not what:
        return ToolResult(False, "need when=<ISO-ts>, what=...")
    log, err = pack_path(ctx, "schedule.jsonl")
    if err:
        return err
    append_jsonl(log, {"when": when, "what": what, "by": ctx.agent_id, "logged_ts": now_iso()})
    return ToolResult(True, f"scheduled @ {when}: {what[:80]}")


async def _schedule_list(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    log, err = pack_path(ctx, "schedule.jsonl")
    if err:
        return err
    rows = read_jsonl(log)
    if not rows:
        return ToolResult(True, "(no scheduled items)")
    rows.sort(key=lambda r: r.get("when", ""))
    return ToolResult(True, "\n".join(f"- {r['when']}: {r['what']}" for r in rows[:50]))


async def _comms_template(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    kind = args.get("kind") or args.get("_pos", "")
    audience = args.get("audience", "team")
    if kind not in {"announcement", "incident", "weekly", "directive_ack"}:
        return ToolResult(False, "kind must be one of: announcement, incident, weekly, directive_ack")
    target, err = pack_path(ctx, f"comms/{kind}.md")
    if err:
        return err
    target.parent.mkdir(parents=True, exist_ok=True)
    skeletons = {
        "announcement":   "# Announcement\n**To:** {audience}\n**From:** {agent}\n**When:** {ts}\n\nWhat: \n\nWhy: \n\nWhat we ask of you: \n",
        "incident":       "# Incident report\n**Severity:** \n**Detected:** \n**Owner:** {agent}\n\n## Summary\n\n## Timeline\n\n## Root cause\n\n## Mitigation\n\n## Follow-ups\n",
        "weekly":         "# Weekly update — {ts}\n**Author:** {agent}\n\n## Highlights\n\n## Lowlights\n\n## Asks\n",
        "directive_ack":  "# Directive ack\n**Audience:** {audience}\n**Author:** {agent}\n\n## Directive\n\n## Plan\n\n## Owners\n\n## Risks\n",
    }
    body = skeletons[kind].format(audience=audience, agent=ctx.agent_id, ts=now_iso())
    target.write_text(body, encoding="utf-8")
    return ToolResult(True, f"wrote comms template -> comms/{kind}.md")


_ROLES: dict[str, str] = {
    "ops_lead": """\
role: ops_lead
rank: 4
system_prompt_template: prompts/base.j2
description: "Owns SOPs, scheduling, and internal comms cadence. Ops pack."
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
  - "fs.*"
  - "sop.*"
  - "schedule.*"
  - "comms.*"
kpis: [outcomes, manager_review, reports_growth]
""",
    "comms_specialist": """\
role: comms_specialist
rank: 5
system_prompt_template: prompts/base.j2
description: "Crafts announcements, incident posts, weekly updates. Ops pack."
authority:
  budget_tokens_per_day: 120000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
  - "fs.*"
  - "comms.*"
kpis: [outcomes, manager_review]
""",
}


def build() -> Pack:
    return Pack(
        name="ops",
        description="Ops: SOPs, scheduling, comms templates.",
        roles=_ROLES,
        tools=[
            Tool("sop.create",      _sop_create,     "Create an SOP. Args: id=<slug>, title=..., steps=a;b;c"),
            Tool("sop.list",        _sop_list,       "List SOPs in your workspace."),
            Tool("schedule.set",    _schedule_set,   "Append a scheduled item. Args: when=<ISO>, what=..."),
            Tool("schedule.list",   _schedule_list,  "List scheduled items."),
            Tool("comms.template",  _comms_template, "Write a comms template. Args: kind=announcement|incident|weekly|directive_ack, audience=..."),
        ],
    )


register_pack("ops", build)

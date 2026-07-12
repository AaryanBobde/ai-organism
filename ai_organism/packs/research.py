"""Research pack — literature search, citation tracking, report drafting.

Offline-safe: `lit.search` returns a deterministic, generated bibliography;
production deployments swap this for an arXiv/Crossref backend. `cite.add`
appends to a workspace `references.bib`; `report.outline` writes a markdown
skeleton.
"""
from __future__ import annotations

import hashlib

from ..agent.tools import Tool, ToolContext, ToolResult
from ._common import pack_path
from . import register_pack
from .core import Pack  # type: ignore


def _generated_results(query: str) -> list[dict]:
    seed = hashlib.sha1(query.encode("utf-8")).hexdigest()
    return [
        {
            "key": f"ref{seed[:6]}{i}",
            "title": f"{query.title()} — perspective {i}",
            "authors": ["Alpha, A.", "Beta, B."] if i % 2 == 0 else ["Gamma, G."],
            "year": 2020 + (int(seed[i], 16) % 6),
            "venue": "Working Papers in Applied Research",
        }
        for i in range(3)
    ]


async def _lit_search(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    q = args.get("query") or args.get("_pos", "")
    if not q:
        return ToolResult(False, "missing 'query'")
    results = _generated_results(q)
    lines = [f"- [{r['key']}] {r['title']} ({r['year']}) — {', '.join(r['authors'])}"
             for r in results]
    return ToolResult(True, "\n".join(lines))


def _bibtex_for(entry: dict) -> str:
    authors = " and ".join(entry.get("authors", []))
    return (
        f"@article{{{entry['key']},\n"
        f"  title = {{{entry['title']}}},\n"
        f"  author = {{{authors}}},\n"
        f"  year = {{{entry['year']}}},\n"
        f"  journal = {{{entry.get('venue','')}}}\n"
        f"}}\n"
    )


async def _cite_add(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    key = args.get("key") or args.get("_pos", "")
    title = args.get("title")
    authors = [a.strip() for a in (args.get("authors") or "").split(";") if a.strip()]
    year = args.get("year")
    venue = args.get("venue") or ""
    if not key or not title or not year:
        return ToolResult(False, "need key=..., title=..., authors=A;B, year=YYYY, venue=...?")
    bib_path, err = pack_path(ctx, "references.bib")
    if err:
        return err
    entry = {"key": key, "title": title, "authors": authors, "year": int(year), "venue": venue}
    bib_path.parent.mkdir(parents=True, exist_ok=True)
    if bib_path.exists() and f"@article{{{key}," in bib_path.read_text(encoding="utf-8"):
        return ToolResult(False, f"citation key '{key}' already in references.bib")
    with bib_path.open("a", encoding="utf-8") as fh:
        fh.write(_bibtex_for(entry))
    return ToolResult(True, f"added citation [{key}] to references.bib")


async def _report_outline(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    title = args.get("title") or args.get("_pos", "")
    sections = [s.strip() for s in (args.get("sections") or "Intro;Method;Results;Discussion").split(";") if s.strip()]
    if not title:
        return ToolResult(False, "missing 'title'")
    rel = args.get("path") or "report.md"
    target, err = pack_path(ctx, rel)
    if err:
        return err
    body = [f"# {title}\n", f"_Author: {ctx.agent_id}_\n"]
    for s in sections:
        body.append(f"\n## {s}\n\n_TBD_\n")
    body.append("\n## References\n\nSee `references.bib`.\n")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("".join(body), encoding="utf-8")
    return ToolResult(True, f"wrote report skeleton to {rel} ({len(sections)} sections)")


_ROLES: dict[str, str] = {
    "literature_scout": """\
role: literature_scout
rank: 5
system_prompt_template: prompts/base.j2
description: "Surveys prior art, builds bibliographies, briefs research_lead. Research pack."
authority:
  budget_tokens_per_day: 150000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
  - "fs.*"
  - "lit.*"
  - "cite.*"
  - "report.*"
kpis: [outcomes, peer_review, manager_review]
""",
    "report_writer": """\
role: report_writer
rank: 5
system_prompt_template: prompts/base.j2
description: "Drafts long-form deliverables citing the team's bibliography. Research pack."
authority:
  budget_tokens_per_day: 150000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
  - "fs.*"
  - "cite.*"
  - "report.*"
kpis: [outcomes, manager_review]
""",
}


def build() -> Pack:
    return Pack(
        name="research",
        description="Research: literature search, citation tracking, report writing.",
        roles=_ROLES,
        tools=[
            Tool("lit.search",     _lit_search,     "Search literature (offline, deterministic results). Args: query=..."),
            Tool("cite.add",       _cite_add,       "Append a BibTeX citation. Args: key=..., title=..., authors=A;B, year=..., venue=..."),
            Tool("report.outline", _report_outline, "Write a report skeleton. Args: title=..., sections=A;B;C, path=report.md"),
        ],
    )


register_pack("research", build)

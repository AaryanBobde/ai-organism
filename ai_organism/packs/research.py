"""Research pack — literature search, citation tracking, report drafting.

`lit.search` looks up published works in Crossref (no key needed). `cite.add`
appends to a workspace `references.bib`; `report.outline` writes a markdown
skeleton.
"""
from __future__ import annotations

import json
import urllib.parse

from ..agent.tools import Tool, ToolContext, ToolResult
from ._common import pack_path
from . import register_pack
from .core import Pack  # type: ignore

_CROSSREF = ("https://api.crossref.org/works?query.bibliographic={q}&rows={n}"
             "&select=DOI,title,author,issued,container-title,type")


def _first(value) -> str:
    v = value[0] if isinstance(value, list) and value else value
    return " ".join(str(v or "").split())


def _reference(item: dict) -> str:
    names = [", ".join(x for x in (a.get("family") or a.get("name"), a.get("given")) if x)
             for a in (item.get("author") or []) if isinstance(a, dict)]
    who = "; ".join(names[:4]) + (" et al." if len(names) > 4 else "")
    parts = (item.get("issued") or {}).get("date-parts") or [[None]]
    year = parts[0][0] if parts and parts[0] else None
    return (f"- {_first(item.get('title')) or '(untitled)'}\n"
            f"  {who or 'authors not listed'} ({year or 'no date'}). "
            f"{_first(item.get('container-title')) or item.get('type') or ''}\n"
            f"  https://doi.org/{item.get('DOI')}")


async def _lit_search(ctx: ToolContext, args: dict[str, str]) -> ToolResult:
    """Real references or none.

    This used to invent titles, authors and venues from a hash of the query and
    return them as search results.
    """
    q = (args.get("query") or args.get("_pos") or "").strip()
    if not q:
        return ToolResult(False, "missing 'query'")
    from ..agent.web_tools import _cfg, _envelope, _fetch_capped
    cfg = _cfg(ctx)
    if not cfg.get("enabled", True):
        return ToolResult(False, "no search was made: web tools are disabled "
                                 "(web_tools_enabled=false). Do not cite works from memory.")
    try:
        n = max(1, min(20, int(args.get("n") or 5)))
    except ValueError:
        n = 5
    url = _CROSSREF.format(q=urllib.parse.quote_plus(q), n=n)
    got = await _fetch_capped(ctx, url, cfg=cfg, skip_domain_allowlist=True)
    if isinstance(got, ToolResult):
        return ToolResult(False, f"search failed, no results: {got.output}")
    try:
        items = json.loads(got[2])["message"]["items"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return ToolResult(False, "search failed: Crossref sent an answer that could not be read")
    items = [i for i in items if isinstance(i, dict) and i.get("DOI")]
    if not items:
        return ToolResult(True, f"(no published works found for {q!r})")
    return ToolResult(True, _envelope(f"crossref:{q}", "\n".join(_reference(i) for i in items)))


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
            Tool("lit.search",     _lit_search,     "Find published works (Crossref): title, authors, year, DOI link. Args: query=..., n=5"),
            Tool("cite.add",       _cite_add,       "Append a BibTeX citation. Args: key=..., title=..., authors=A;B, year=..., venue=..."),
            Tool("report.outline", _report_outline, "Write a report skeleton. Args: title=..., sections=A;B;C, path=report.md"),
        ],
    )


register_pack("research", build)

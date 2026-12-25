"""AI Organism Founder CLI."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

# Windows consoles often default to a legacy code page (e.g. cp1252) that cannot
# encode the Unicode glyphs the CLI prints (✓, box-drawing, em-dashes). Without
# this, the very first `ai-organism init` crashes with UnicodeEncodeError on a fresh
# Windows install. Force UTF-8 output; errors="replace" keeps it safe even when
# the terminal font lacks a particular glyph.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        pass

import typer
from rich.console import Console
from rich.table import Table

from .agent.builtin_tools import register_builtin_tools
from .agent.runtime import Runtime
from .agent.tools import ToolRegistry
from .bootstrap import seed_default_org, write_defaults
from .bus import MessageBus
from .config import CompanyConfig, load_role_templates
from .control import ControlState
from .db import connect, init_db
from .llm import build_gateway
from .org import OrgRegistry
from .org.audit import Auditor
from .org.promotion import PromotionEngine
from .reviews import ReviewPeriod
from .scheduler import Scheduler
from .storage.paths import Paths
from .tasks import TaskRegistry
from .util import now_iso, read_audit_payload, write_audit

app = typer.Typer(add_completion=False, help="AI Organism — autonomous AI company on a single API key.")
agent_app = typer.Typer(help="Per-agent operations.")
app.add_typer(agent_app, name="agent")
console = Console()


@app.callback()
def _configure(
    log_level: str = typer.Option(
        None, "--log-level",
        help="Diagnostic log level (debug/info/warning/error). "
             "Overrides AI_ORGANISM_LOG_LEVEL (default: warning).",
    ),
    root: str = typer.Option(
        None, "--root",
        help="Company root directory (holds config/ and data/). "
             "Overrides AI_ORGANISM_ROOT; defaults to the current directory.",
    ),
) -> None:
    """Configure process-wide diagnostics before running any command."""
    from .logging_config import configure_logging
    configure_logging(log_level)
    if root:
        os.environ["AI_ORGANISM_ROOT"] = str(Path(root).expanduser())

review_app = typer.Typer(help="Review-period operations.")
app.add_typer(review_app, name="review-period")

promotion_app = typer.Typer(help="Promotion / demote / fire / hire engine.")
app.add_typer(promotion_app, name="promotion")

speciation_app = typer.Typer(help="Speciation — grow / retire roles by niche demand.")
app.add_typer(speciation_app, name="speciation")

audit_app = typer.Typer(help="Auditor — anti-collusion checks.")
app.add_typer(audit_app, name="audit")

pack_app = typer.Typer(help="Domain packs — install role bundles + tools.")
app.add_typer(pack_app, name="pack")


@pack_app.command("list")
def pack_list() -> None:
    """List all available domain packs."""
    from .packs import get_pack, list_packs
    names = list_packs()
    if not names:
        console.print("[yellow]no packs registered[/]")
        return
    table = Table(title="Available packs")
    for col in ("name", "roles", "tools", "description"):
        table.add_column(col, overflow="fold")
    for n in names:
        pk = get_pack(n)
        table.add_row(
            n,
            ", ".join(sorted(pk.roles.keys())),
            ", ".join(t.name for t in pk.tools),
            pk.description,
        )
    console.print(table)


@pack_app.command("show")
def pack_show(name: str) -> None:
    """Print the role yamls + tool list for a single pack."""
    from .packs import get_pack
    try:
        pk = get_pack(name)
    except KeyError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1)
    console.print(f"[bold]{pk.name}[/] — {pk.description}")
    console.print(f"\n[bold]Tools:[/] {', '.join(t.name for t in pk.tools)}")
    console.print(f"[bold]Roles:[/] {', '.join(sorted(pk.roles.keys()))}")
    for role, text in pk.roles.items():
        console.print(f"\n[cyan]--- {role}.yaml ---[/]")
        console.print(text)


@pack_app.command("install")
def pack_install(
    name: str,
    force: bool = typer.Option(False, "--force", "-f",
                               help="Overwrite existing role yamls of the same name."),
) -> None:
    """Copy a pack's role yamls into config/roles/."""
    from .packs import get_pack
    try:
        pk = get_pack(name)
    except KeyError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1)
    p = _paths()
    p.config_dir.mkdir(parents=True, exist_ok=True)
    p.roles_dir.mkdir(parents=True, exist_ok=True)
    written = pk.install(p.roles_dir, force=force)
    if not written:
        console.print(
            f"[yellow]nothing to install[/]: all of {sorted(pk.roles.keys())} "
            f"already exist (use --force to overwrite)."
        )
        return
    console.print(f"[green]✓ installed pack[/] [bold]{name}[/]: "
                  f"wrote {len(written)} role yaml(s) -> {p.roles_dir}")
    for role in written:
        console.print(f"  - {role}.yaml")


@promotion_app.command("run")
def promotion_run(
    period: str = typer.Option(..., "--period", "-p", help="Period label, e.g. P0001"),
    fill: bool = typer.Option(False, "--fill",
                              help="After applying actions, hire fresh agents into open vacancies."),
) -> None:
    """Apply promotion / demotion / firing rules for the given period."""
    p, cfg, roles, reg, _bus, _tools = _load_all()
    eco = _economy_ledger(p, cfg) if cfg.economy.starvation_enabled else None
    eng = PromotionEngine(
        paths=p, registry=reg, role_templates=roles,
        thresholds=(cfg.promotion_thresholds.promote,
                    cfg.promotion_thresholds.demote,
                    cfg.promotion_thresholds.fire),
        population=_population_dynamics(p, cfg),
        economy=eco,
        starvation_threshold=float(cfg.economy.starvation_threshold),
    )
    res = eng.apply(period)
    table = Table(title=f"Promotion actions for {period}")
    for col in ("agent", "action", "score", "detail"):
        table.add_column(col, overflow="fold")
    for a in res.actions:
        table.add_row(
            a.agent_id,
            a.kind,
            f"{a.score:.3f}" if a.score is not None else "-",
            a.detail,
        )
    console.print(table)
    if fill:
        core_caps = (cfg.memory.core_soft_cap, cfg.memory.core_hard_cap) if cfg.memory else None
        organism = None
        if getattr(cfg, "organism_enabled", False):
            from .organism import Organism, organism_config_from_company
            organism = Organism(paths=p, config=organism_config_from_company(cfg))
        filled = eng.fill_open_vacancies(
            carryover_enabled=cfg.memory_carryover_enabled,
            core_caps=core_caps,
            organism=organism,
            review_period_turns=cfg.review_period_turns,
        )
        console.print(f"[green]\u2713[/] hired {len(filled)} replacements: "
                      + ", ".join(f"{aid} (vacancy #{vid})" for vid, aid in filled))


@audit_app.command("run")
def audit_run() -> None:
    """Scan the review history for suspicious peer-review patterns."""
    p, _cfg, _roles, _reg, _bus, _tools = _load_all()
    auditor = Auditor(p.db_path)
    flags = auditor.scan_peer_collusion()
    if not flags:
        console.print("[green]\u2713[/] no suspicious patterns found")
        return
    table = Table(title="Suspicious peer-review patterns")
    for col in ("reviewer", "reviewee", "count", "avg", "direction"):
        table.add_column(col)
    for f in flags:
        table.add_row(f.reviewer_id, f.reviewee_id, str(f.count), f"{f.avg_score:.2f}", f.direction)
    console.print(table)


@review_app.command("run")
def review_period_run(
    period: str = typer.Option(..., "--period", "-p", help="Period label, e.g. P0001"),
    request_managers: bool = typer.Option(False, "--request-managers",
                                          help="Send review.request messages to managers."),
) -> None:
    """Collect KPIs, optionally request manager reviews, and finalize composites."""
    p, cfg, _roles, reg, bus, _tools = _load_all()
    rp = ReviewPeriod(
        paths=p, registry=reg, period=period,
        composite_weights=cfg.composite_weights.model_dump(),
        min_components=cfg.min_composite_components,
        min_outcome_tasks=cfg.min_outcome_tasks,
    )
    kpis = rp.collect_kpis()
    sent = rp.request_manager_reviews(bus) if request_managers else 0
    finals = rp.finalize()
    table = Table(title=f"Review period {period}")
    for col in ("agent", "outcomes", "reports", "mgr", "peers", "composite"):
        table.add_column(col)
    for aid, br in finals.items():
        c = br.components
        table.add_row(
            aid,
            f"{c['outcomes']:.2f}" if c['outcomes'] is not None else "-",
            f"{c['reports_growth']:.2f}" if c['reports_growth'] is not None else "-",
            f"{c['manager_review']:.2f}" if c['manager_review'] is not None else "-",
            f"{c['peer_review']:.2f}" if c['peer_review'] is not None else "-",
            f"{br.score:.3f}" if br.score is not None else "-",
        )
    console.print(table)
    console.print(f"[green]\u2713[/] {len(kpis)} agents collected, "
                  f"{sent} review-request messages sent, {len(finals)} composites stored.")


def _paths() -> Paths:
    # Honor AI_ORGANISM_ROOT (set by --root or the environment) so the CLI and
    # the dashboard (web.app._autoload) always resolve to the same company root.
    root = os.environ.get("AI_ORGANISM_ROOT") or Path.cwd()
    return Paths(root=Path(root))


def _load_all() -> tuple[Paths, CompanyConfig, dict, OrgRegistry, MessageBus, ToolRegistry]:
    p = _paths()
    # Bring an existing company's schema up to date (no-op when current, and
    # a missing DB stays missing — `ai-organism init` owns creation).
    from .db import ensure_migrated
    ensure_migrated(p.db_path)
    cfg = CompanyConfig.load(p.company_yaml)
    roles = load_role_templates(p.roles_dir)
    reg = OrgRegistry(p.db_path)
    bus = MessageBus(p.db_path)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    return p, cfg, roles, reg, bus, tools


def _economy_ledger(p: Paths, cfg: CompanyConfig, *, force: bool = False):
    """Build the energy ledger from company config, or None when disabled."""
    ec = getattr(cfg, "economy", None)
    if ec is None or (not force and not getattr(ec, "enabled", False)):
        return None
    from .organism.economy import EnergyLedger
    return EnergyLedger(p.db_path, seed_energy=int(ec.seed_energy))


def _population_dynamics(p: Paths, cfg: CompanyConfig):
    """Build the ecosystem guard from company config, or None when disabled."""
    pc = getattr(cfg, "population", None)
    if pc is None or not getattr(pc, "enabled", False):
        return None
    from .organism.population import PopulationDynamics, PopulationPolicy
    policy = PopulationPolicy(
        enabled=True,
        min_population=pc.min_population,
        min_per_organ=pc.min_per_organ,
        max_cull_fraction=pc.max_cull_fraction,
        min_cull_fraction=pc.min_cull_fraction,
        per_capita_daily_tokens=pc.per_capita_daily_tokens,
        require_regeneration=pc.require_regeneration,
        allow_backfilled_niche_fire=pc.allow_backfilled_niche_fire,
    )
    return PopulationDynamics(
        p.db_path, policy, daily_budget=int(cfg.tokens_per_day_global or 0)
    )


def _niche_policy(cfg: CompanyConfig, *, force_enabled: bool = False):
    """Build a NichePolicy from config (used for both reading and enforcement)."""
    from .organism.niche import NichePolicy
    return NichePolicy(
        enabled=bool(force_enabled or getattr(cfg, "speciation_enabled", False)),
        backlog_per_agent_grow=float(getattr(cfg, "niche_backlog_per_agent_grow", 3.0)),
        min_backlog_grow=int(getattr(cfg, "niche_min_backlog_grow", 3)),
        idle_window_minutes=int(getattr(cfg, "niche_idle_window_minutes", 1440)),
        collapse_min_agents=int(getattr(cfg, "niche_collapse_min_agents", 1)),
    )


def _niche_dynamics(p: Paths, reg, cfg: CompanyConfig):
    """Ecosystem niche controller, or None when speciation is disabled."""
    if not getattr(cfg, "speciation_enabled", False):
        return None
    from .organism.niche import NicheDynamics
    return NicheDynamics(paths=p, registry=reg, policy=_niche_policy(cfg),
                         population=_population_dynamics(p, cfg))


@app.command()
def init() -> None:
    """Bootstrap a new AI Organism company in the current directory."""
    p = _paths()
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    # The DB can hold the LLM API key (plaintext-fallback path); tighten perms.
    try:
        import stat
        p.db_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    console.print(f"[green]✓[/] initialized AI Organism at {p.root}")
    console.print(f"  config:  {p.config_dir}")
    console.print(f"  data:    {p.data_dir}")
    console.print(f"  db:      {p.db_path}")
    console.print('\nNext: [bold]ai-organism seed[/] to hire the default org, then '
                  '[bold]ai-organism web[/] — the dashboard\'s guided setup (/welcome) '
                  'walks you through connecting an AI provider (free Google AI Studio '
                  'keys work) and sending your first directive.')


@app.command()
def evaluate(
    agent_id: str = typer.Argument(..., help="Agent id to evaluate"),
    score: float = typer.Argument(..., help="Founder score in [0.0, 1.0]"),
    period: str | None = typer.Option(None, "--period", help="Review period (default: current)"),
    note: str | None = typer.Option(None, "--note", help="Optional rubric note"),
) -> None:
    """Record a Founder ground-truth evaluation for an agent.

    Writes a `founder_eval` KPI for the period and an audit row. When
    `composite_weights.founder_eval > 0` in company.yaml, this signal flows
    into the composite at the next finalize.
    """
    if not 0.0 <= score <= 1.0:
        console.print("[red]score must be in [0.0, 1.0][/]")
        raise typer.Exit(2)
    p, cfg, _roles, reg, _bus, _tools = _load_all()
    if reg.get(agent_id) is None:
        console.print(f"[red]unknown agent: {agent_id}[/]")
        raise typer.Exit(2)
    period = period or _current_period_label()
    from .reviews.kpis import KPICollector
    KPICollector(p.db_path).upsert(
        agent_id=agent_id, period=period, metric="founder_eval", value=float(score)
    )
    with connect(p.db_path) as c:
        write_audit(c, event="kpi.founder_eval", actor_id=None,
                    payload={"agent_id": agent_id, "period": period,
                             "score": float(score), "note": note})
    console.print(f"[green]✓[/] recorded founder_eval={score} for {agent_id} ({period})")


def _current_period_label() -> str:
    """Return today's UTC date as YYYY-MM-DD, used as a default review period."""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


@app.command()
def seed() -> None:
    """Seed the default 8-agent org chart."""
    p, _cfg, roles, reg, _bus, _tools = _load_all()
    if reg.all_active():
        console.print("[yellow]company already has active agents; refusing to seed[/]")
        raise typer.Exit(1)
    name_to_id = seed_default_org(p, reg, roles)
    console.print(f"[green]✓ seeded[/] {len(name_to_id)} agents")
    # Seed gen-0 genomes for each role (idempotent; no-op if disabled).
    try:
        from .bootstrap import seed_genesis_genomes
        n_g = seed_genesis_genomes(p, roles)
        if n_g:
            console.print(f"[green]✓ seeded[/] {n_g} genesis genomes")
    except Exception as e:  # noqa: BLE001
        console.print(f"[yellow]note:[/] genome seeding skipped: {e}")
    console.print(reg.chart())


@app.command()
def tasks(
    owner: str | None = typer.Option(None, "--owner"),
    status: str | None = typer.Option(None, "--status"),
    tree: str | None = typer.Option(None, "--tree", help="Render the tree rooted at this task id"),
) -> None:
    """List tasks or render a task tree."""
    p, _, _, _, _, _ = _load_all()
    tr = TaskRegistry(p.db_path)
    if tree:
        console.print(tr.tree(tree))
        return
    rows = tr.list(owner_id=owner, status=status, limit=100)
    if not rows:
        console.print("[yellow]no tasks[/]")
        return
    table = Table(title="Tasks")
    for col in ("id", "status", "title", "owner", "parent"):
        table.add_column(col, overflow="fold")
    for t in rows:
        table.add_row(t.id, t.status, t.title, t.owner_id or "-", t.parent_id or "-")
    console.print(table)


@app.command()
def hire(
    role: str = typer.Argument(..., help="Role name (must match config/roles/<role>.yaml)"),
    name: str = typer.Option(..., "--name", "-n"),
    manager: str | None = typer.Option(None, "--manager", "-m", help="Manager agent_id"),
) -> None:
    """Hire a new agent into the company."""
    p, _cfg, roles, reg, _bus, _tools = _load_all()
    if role not in roles:
        console.print(f"[red]unknown role[/]: {role}. Available: {', '.join(sorted(roles))}")
        raise typer.Exit(1)
    rt = roles[role]
    rec = reg.hire(name=name, role=rt.role, rank=rt.rank, manager_id=manager)
    from .agent.agent import Agent
    Agent.hydrate(p, rec, rt)
    console.print(f"[green]✓ hired[/] {rec.name} as {rec.role} (rank {rec.rank}) — id=[bold]{rec.id}[/]")


@app.command()
def fire(agent_id: str, reason: str = typer.Option("", "--reason", "-r")) -> None:
    _, _, _, reg, _, _ = _load_all()
    if reg.get(agent_id) is None:
        console.print(f"[red]no such agent[/]: {agent_id}")
        raise typer.Exit(1)
    reg.fire(agent_id, reason)
    console.print(f"[yellow]✗ fired[/] {agent_id} ({reason or 'no reason'})")


@app.command()
def directive(
    body: str = typer.Argument(..., help="Directive text"),
    to: str | None = typer.Option(None, "--to", help="Recipient agent_id (default: highest-ranked)"),
) -> None:
    _, _, _, reg, bus, _ = _load_all()
    if to is None:
        agents = reg.all_active()
        if not agents:
            console.print("[red]no active agents[/]. Hire someone first.")
            raise typer.Exit(1)
        to = agents[0].id
    mid = bus.send(sender_id=None, recipient_id=to, kind="directive", body=body, subject="Founder directive")
    console.print(f"[green]✓ directive sent[/] to [bold]{to}[/] as message #{mid}")


def _build_run_scheduler(p, cfg, roles, reg, bus, tools):
    """Gateway + runtime + scheduler exactly as `ai-organism run` wires them.

    Raises on gateway-construction failure — callers translate to a CLI error.
    """
    # backend_name=None → resolve from dashboard Settings, then AI_ORGANISM_BACKEND,
    # then config default, and hot-reload if the Founder changes it mid-run.
    from .llm.tiers import tier_specs_from_config
    gw = build_gateway(
        None,
        db_path=p.db_path,
        default_backend=cfg.default_backend,
        tokens_per_day_global=cfg.tokens_per_day_global,
        max_consecutive_failures=cfg.max_consecutive_failures,
        circuit_breaker_cooldown_seconds=cfg.circuit_breaker_cooldown_seconds,
        tier_specs=tier_specs_from_config(cfg),
    )
    runtime = Runtime(
        paths=p, gateway=gw, bus=bus, tools=tools,
        company_name=cfg.name, company_mission=cfg.mission, product_brief=cfg.product_brief,
        review_period_turns=cfg.review_period_turns,
    )
    from .scheduler.worker import Weights
    sw = cfg.scheduler_weights
    weights = Weights(
        urgency=sw.urgency, rank_inverse=sw.rank_inverse,
        staleness=sw.staleness, pinned=sw.pinned,
    ) if sw is not None else None
    core_caps = (cfg.memory.core_soft_cap, cfg.memory.core_hard_cap) if cfg.memory else None
    sched = Scheduler(
        paths=p, registry=reg, runtime=runtime, roles=roles,
        weights=weights, core_caps=core_caps,
        schedule_idle_agents=cfg.schedule_idle_agents,
        auto_cycle=cfg.auto_cycle_enabled,
        sleep_enabled=cfg.sleep_enabled,
        briefing_enabled=cfg.briefing_enabled,
    )
    return gw, sched


async def _drive_scheduler(sched, *, turns: int, wait_for_work: bool) -> int:
    """Tick the scheduler until `turns` complete (or the org runs dry).

    This is the canonical CLI run loop — honors pause/shutdown, budget stops,
    idle dreaming, and the daily briefing. Returns the number of completed turns.
    """
    from rich.markup import escape as _escape
    from .llm.gateway import BudgetExceededError
    completed = 0
    # Cap cumulative backoff-idle so a broken backend can't hang the CLI
    # (unless --wait-for-work, where the worker perseveres).
    idle_budget_s = 65.0
    idle_waited = 0.0
    while completed < turns:
            # Honor Founder controls (CLI or dashboard) on every iteration.
            if sched.control.is_shutdown_requested():
                console.print("[yellow]shutdown requested; stopping[/]")
                break
            if sched.control.is_paused():
                # Hold here (don't burn the idle budget) until resumed/shutdown.
                await asyncio.sleep(0.2)
                continue
            try:
                r = await sched.tick()
            except BudgetExceededError as e:
                console.print(f"[yellow]global daily token budget exhausted; "
                              f"stopping[/] ({e})")
                break
            if r is None:
                kind, wait = sched.triage()
                if kind == "none":
                    console.print("[yellow]no eligible agents; stopping[/]")
                    break
                if kind == "blocked":
                    if wait_for_work:
                        await asyncio.sleep(30.0)  # per-agent caps reset at UTC midnight
                        continue
                    console.print("[yellow]all agents over their daily token "
                                  "budget; stopping[/]")
                    break
                if kind == "idle":
                    # Idle is when the organism dreams: consolidate one
                    # agent's episodic memory into durable lessons.
                    slept = await sched.sleep_one()
                    if slept:
                        console.print(f"[cyan]💤 {slept} dreamed[/] "
                                      "(memory consolidated)")
                        continue
                    if await sched.maybe_brief():
                        console.print("[cyan]📰 daily briefing delivered[/] "
                                      "(reply in chat to steer)")
                        continue
                    if wait_for_work:
                        await asyncio.sleep(5.0)  # poll for new directives
                        continue
                    console.print("[yellow]agents idle (no unread messages, no "
                                  "open tasks); stopping. Send a directive to "
                                  "wake them up.[/]")
                    break
                if kind == "ready":
                    # A turn just failed (backoff applied) or an agent vanished
                    # mid-pick; brief pause, then retry.
                    await asyncio.sleep(0.05)
                    continue
                # kind == "backoff"
                nap = min(max(wait or 0.05, 0.05), 5.0)
                await asyncio.sleep(nap)
                if not wait_for_work:
                    idle_waited += nap
                    if idle_waited >= idle_budget_s:
                        console.print("[yellow]agents stuck in failure backoff; "
                                      "stopping[/]")
                        break
                continue
            idle_waited = 0.0
            completed += 1
            tools_summary = ", ".join(
                f"{t['tool']}{'✓' if t['ok'] else '✗'}" for t in r["tool_outputs"]
            ) or "(no tools)"
            console.print(
                f"[bold]{completed:02d}[/] [magenta]{r['agent_id']}[/] "
                f"tokens={r['tokens']} {r['duration_ms']}ms tools={_escape('[' + tools_summary + ']')}"
            )
            if r["prose"]:
                console.print(f"    [dim]{r['prose'][:200]}[/]")
    return completed


@app.command()
def run(
    turns: int = typer.Option(5, "--turns", "-t"),
    wait_for_work: bool = typer.Option(
        False, "--wait-for-work",
        help="Keep polling for new directives instead of exiting when the "
             "org runs out of work (used by the dashboard worker).",
    ),
) -> None:
    """Run the scheduler for N turns (one LLM call per turn)."""
    p, cfg, roles, reg, bus, tools = _load_all()
    try:
        gw, sched = _build_run_scheduler(p, cfg, roles, reg, bus, tools)
    except Exception as e:  # noqa: BLE001
        console.print(f"[red]failed to build LLM gateway[/]: {e}")
        raise typer.Exit(1)
    if gw.backend_name == "unconfigured":
        console.print(
            "[red]no AI provider configured[/]. Open the dashboard "
            "([bold]ai-organism web[/] → the /welcome setup guide or Settings) "
            "and connect one — Google AI Studio offers a free Gemini key — or "
            "set AI_ORGANISM_BACKEND and the provider's key env var.")
        raise typer.Exit(2)
    console.print(f"[cyan]running scheduler[/] backend={gw.backend_name} turns={turns}")
    from .db import connect
    with connect(p.db_path) as c:
        seen = c.execute("SELECT COALESCE(MAX(id), 0) AS n FROM messages").fetchone()["n"]
    try:
        asyncio.run(_drive_scheduler(sched, turns=turns, wait_for_work=wait_for_work))
    finally:
        _print_founder_mail(p, since_id=seen)


def _print_founder_mail(p, *, since_id: int) -> None:
    """What agents told the Founder during this run.

    The run log shows only the start of each agent's private notes, so an answer
    or a question for the Founder went unseen unless they opened the dashboard.
    """
    from rich.markup import escape
    from .db import connect
    with connect(p.db_path) as c:
        rows = c.execute(
            "SELECT sender_id, kind, subject, body FROM messages "
            "WHERE recipient_id IS NULL AND id > ? ORDER BY id", (since_id,)).fetchall()
    for r in rows:
        tag = "needs you" if r["kind"] == "escalation" else "to you"
        console.print(f"\n[bold green]✉ {r['sender_id']} {tag}[/]"
                      + (f" [bold]{escape(r['subject'])}[/]" if r["subject"] else ""))
        console.print(escape(r["body"]))


@app.command()
def maintain(
    turns: int = typer.Option(
        200, "--turns", "-t",
        help="Max agent turns this session (the daily token budget can stop "
             "it sooner)."),
    issues: int = typer.Option(
        20, "--issues",
        help="How many open GitHub issues to ingest as tasks first (0 = skip)."),
    owner: str = typer.Option(
        None, "--owner",
        help="Agent id to own ingested issue tasks (default: highest-ranked)."),
    brief: bool = typer.Option(
        True, "--brief/--no-brief",
        help="Deliver a Founder briefing when the session ends."),
    fix_prs: bool = typer.Option(
        True, "--fix-prs/--no-fix-prs",
        help="Turn failing open PRs into bounded repair tasks first "
             "(capped by habitat.max_fix_attempts)."),
) -> None:
    """Autonomous maintainer session: ingest repo issues → work → brief you.

    One command for the overnight loop — the company pulls the habitat repo's
    open issues in as tasks, works within its token budget (pushes and PRs
    still wait for your approval), and ends by composing the Founder briefing.
    Wake up, read the briefing, approve the PRs.
    """
    from .agent.repo_tools import fetch_issues, habitat_config_dict
    p, cfg, roles, reg, bus, tools = _load_all()
    hc = habitat_config_dict(cfg, p.db_path)
    if not hc.get("enabled") or not hc.get("remote"):
        console.print(
            "[red]no habitat configured[/] — `maintain` runs the company "
            "against a real repository. Set `habitat.enabled: true` and "
            "`habitat.remote:` in company.yaml (see `ai-organism habitat "
            "status`), or use `ai-organism run` for habitat-free work.")
        raise typer.Exit(1)

    session_start = now_iso()

    # 1) Real demand in: open GitHub issues become tasks (idempotent).
    if issues > 0 and hc.get("github_repo"):
        fetched = asyncio.run(fetch_issues(hc, n=issues))
        if isinstance(fetched, str):
            console.print(f"[yellow]issue ingest skipped[/]: {fetched}")
        elif fetched:
            made, task_owner = _ingest_issues_as_tasks(p, reg, fetched, owner)
            console.print(
                f"[green]✓[/] issues: {made} new task(s) for "
                f"[bold]{task_owner}[/] ({len(fetched) - made} already ingested)")
        else:
            console.print(f"[dim]no open issues on {hc['github_repo']}[/]")
    elif issues > 0:
        console.print("[dim]git-only habitat (no `habitat.github_repo`) — "
                      "skipping issue ingest; working existing tasks.[/]")

    # 1.5) The round-trip: red PRs come back in as bounded repair tasks
    # (capped at habitat.max_fix_attempts per PR, never stacked).
    if fix_prs and hc.get("github_repo"):
        made, roundtrip_notes = _ingest_red_prs_as_fix_tasks(p, reg, hc,
                                                             owner=owner)
        for t in made:
            console.print(f"[yellow]⟳[/] fix task: {t}")
        for note in roundtrip_notes:
            console.print(f"[dim]{note}[/]")

    # 2) Work: the normal scheduler loop, within the token budget.
    try:
        gw, sched = _build_run_scheduler(p, cfg, roles, reg, bus, tools)
    except Exception as e:  # noqa: BLE001
        console.print(f"[red]failed to build LLM gateway[/]: {e}")
        raise typer.Exit(1)
    console.print(f"[cyan]maintainer session[/] backend={gw.backend_name} "
                  f"max turns={turns}")
    completed = asyncio.run(_drive_scheduler(sched, turns=turns,
                                             wait_for_work=False))

    # 3) Report: what the session produced and what awaits the Founder.
    with connect(p.db_path) as c:
        done = c.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE status='done' "
            "AND updated_ts >= ?", (session_start,)).fetchone()["n"]
        verified = c.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE status='done' "
            "AND evaluator_id='verifier:auto' AND updated_ts >= ?",
            (session_start,)).fetchone()["n"]
        shipped = c.execute(
            "SELECT COUNT(*) AS n FROM artifacts WHERE created_ts >= ?",
            (session_start,)).fetchone()["n"]
        approvals = c.execute(
            "SELECT COUNT(*) AS n FROM tool_approvals WHERE status='pending'"
        ).fetchone()["n"]
        pushes = c.execute(
            "SELECT COUNT(*) AS n FROM audit_log WHERE ts >= ? "
            "AND event IN ('habitat.pushed','habitat.pr.opened',"
            "'habitat.pr.merged')",
            (session_start,)).fetchone()["n"]
    console.print(
        f"\n[bold]session summary[/]  turns={completed} · tasks done={done} "
        f"(machine-verified {verified}) · deliverables={shipped} · "
        f"pushes/PRs={pushes}")
    if approvals:
        console.print(
            f"[yellow]⏳ {approvals} approval(s) pending[/] — pushes/PRs are "
            "waiting on you: `ai-organism approval list`")

    # 4) Brief the Founder — same channel the daily briefing uses.
    if brief:
        from rich.markdown import Markdown
        from rich.panel import Panel
        from .briefing import Briefer, briefing_config_from_company
        knobs = briefing_config_from_company(cfg)
        knobs.pop("enabled", None)
        briefer = Briefer(p, gw, company_name=cfg.name, **knobs)
        res = asyncio.run(briefer.compose(force=True))
        if res.body:
            console.print(Panel(
                Markdown(res.body),
                title=f"📰 Maintainer briefing — from {res.author_id or 'the CEO'}",
                border_style="cyan"))
            console.print('[dim]steer the company: ai-organism briefing '
                          '--reply "..."[/]')


@app.command()
def org() -> None:
    _, _, _, reg, _, _ = _load_all()
    console.print(reg.chart())


@app.command()
def tail(n: int = typer.Option(20, "--n")) -> None:
    """Show the last N messages across the whole company."""
    p, _, _, _, _, _ = _load_all()
    with connect(p.db_path) as c:
        rows = c.execute(
            "SELECT id, ts, sender_id, recipient_id, kind, subject, body "
            "FROM messages ORDER BY id DESC LIMIT ?",
            (n,),
        ).fetchall()
    table = Table(title="Recent messages")
    for col in ("id", "ts", "from", "to", "kind", "subject", "body"):
        table.add_column(col, overflow="fold")
    for r in reversed(rows):
        table.add_row(
            str(r["id"]), r["ts"],
            r["sender_id"] or "founder",
            r["recipient_id"] or "founder",
            r["kind"],
            (r["subject"] or "")[:40],
            (r["body"] or "")[:120],
        )
    console.print(table)


@agent_app.command("show")
def agent_show(agent_id: str) -> None:
    _, _, _, reg, _, _ = _load_all()
    a = reg.get(agent_id)
    if a is None:
        console.print(f"[red]no such agent[/]: {agent_id}")
        raise typer.Exit(1)
    console.print(a)
    reports = reg.reports_of(agent_id)
    if reports:
        console.print("\n[bold]Reports:[/]")
        for r in reports:
            console.print(f"  - {r.name} ({r.role}, rank {r.rank}, id={r.id})")


@agent_app.command("memory")
def agent_memory(agent_id: str) -> None:
    p, _, _, reg, _, _ = _load_all()
    a = reg.get(agent_id)
    if a is None:
        console.print(f"[red]no such agent[/]: {agent_id}")
        raise typer.Exit(1)
    core = (p.agent_dir(agent_id) / "core_memory.md")
    if core.exists():
        console.print(f"[bold]Core memory ({core}):[/]\n")
        console.print(core.read_text(encoding="utf-8"))
    else:
        console.print("[yellow]no core memory yet[/]")


@agent_app.command("logs")
def agent_logs(agent_id: str, n: int = typer.Option(20, "--n")) -> None:
    p, _, _, _, _, _ = _load_all()
    from .memory import EpisodicMemory
    em = EpisodicMemory(p.agent_dir(agent_id) / "episodic.sqlite")
    rows = em.recent(n=n)
    for r in reversed(rows):
        console.print(f"[dim]{r['ts']}[/] [cyan]{r['kind']}[/] {r['title'] or ''}")
        console.print(f"  {(r['body'] or '')[:300]}")


# ---------------- Founder runtime control ----------------

@app.command()
def pause() -> None:
    """Stop the scheduler from picking new agents until `resume`."""
    p = _paths()
    ControlState(p.db_path).pause()
    console.print("[yellow]⏸ paused[/]. The scheduler will idle until [bold]ai-organism resume[/].")


@app.command()
def resume() -> None:
    """Un-pause the scheduler."""
    p = _paths()
    ControlState(p.db_path).resume()
    console.print("[green]▶ resumed[/].")


@app.command()
def shutdown() -> None:
    """Ask the scheduler to drain and exit at the next clean boundary."""
    p = _paths()
    ControlState(p.db_path).request_shutdown()
    console.print("[red]⏻ shutdown requested[/]. Running schedulers will exit at the next tick.")


@app.command("status")
def status_cmd() -> None:
    """Show paused/shutdown flags + headline counts."""
    p = _paths()
    ctrl = ControlState(p.db_path)
    with connect(p.db_path) as c:
        agents = c.execute("SELECT COUNT(*) AS n FROM agents WHERE status='active'").fetchone()["n"]
        turns = c.execute("SELECT COUNT(*) AS n FROM turns").fetchone()["n"]
        unread = c.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE recipient_id IS NULL AND kind='escalation'"
        ).fetchone()["n"]
    from .vitals import compute_vitals
    cfg = CompanyConfig.load(p.company_yaml)
    v = compute_vitals(p.db_path, token_budget=int(cfg.tokens_per_day_global or 0),
                       paused=ctrl.is_paused(), shutdown=ctrl.is_shutdown_requested())
    color = _VITALS_COLOR.get(v.state, "white")
    console.print(f"state:    [{color} bold]{v.state_label}[/]  "
                  f"[dim](vitality {v.vitality}% · pulse {v.pulse_bpm:.1f}/min)[/]")
    console.print(f"paused:   [bold]{ctrl.is_paused()}[/]")
    console.print(f"shutdown: [bold]{ctrl.is_shutdown_requested()}[/]")
    console.print(f"agents:   {agents} active")
    console.print(f"turns:    {turns} total")
    console.print(f"escalations to founder: {unread}")
    console.print("[dim]→ run [bold]ai-organism vitals[/] for full vital signs[/]")


# State → rich color, shared by `status` and `vitals`.
_VITALS_COLOR = {
    "thriving": "green", "steady": "cyan", "strained": "yellow",
    "feverish": "red", "resting": "magenta", "awakening": "bright_cyan",
    "dormant": "grey50",
}
_VITALS_GLYPH = {
    "thriving": "❧", "steady": "◷", "strained": "◑", "feverish": "✺",
    "resting": "☾", "awakening": "✶", "dormant": "○",
}


def _vital_bar(pct: int, color: str, width: int = 22) -> str:
    pct = max(0, min(100, int(pct)))
    fill = round(width * pct / 100)
    return f"[{color}]{'█' * fill}[/][grey30]{'░' * (width - fill)}[/]"


@app.command("vitals")
def vitals_cmd() -> None:
    """Read the organism's vital signs — pulse, metabolism, vitality, evolution."""
    from rich.panel import Panel
    from rich.text import Text

    from .vitals import compute_vitals
    p = _paths()
    ctrl = ControlState(p.db_path)
    cfg = CompanyConfig.load(p.company_yaml)
    v = compute_vitals(p.db_path, token_budget=int(cfg.tokens_per_day_global or 0),
                       paused=ctrl.is_paused(), shutdown=ctrl.is_shutdown_requested())
    color = _VITALS_COLOR.get(v.state, "white")
    glyph = _VITALS_GLYPH.get(v.state, "●")

    lines: list[str] = []
    heart = "♥" if v.alive else "♡"
    lines.append(f"[{color} bold]{glyph}  {v.state_label.upper()}[/]"
                 f"    [{color}]{heart}[/] [dim]{v.pulse_bpm:.1f} beats/min · {v.pulse_descriptor}[/]")
    lines.append("")
    lines.append(f"  Vitality    {_vital_bar(v.vitality, color)}  [bold]{v.vitality}%[/]")
    stress_color = "red" if v.stress >= 60 else ("yellow" if v.stress >= 30 else "green")
    lines.append(f"  Stress      {_vital_bar(v.stress, stress_color)}  {v.stress}%")
    if v.token_budget:
        bpc = "red" if v.budget_pct >= 90 else ("yellow" if v.budget_pct >= 70 else "cyan")
        lines.append(f"  Energy      {_vital_bar(v.budget_pct, bpc)}  "
                     f"{v.tokens_today:,} / {v.token_budget:,} tok today")
    lines.append("")
    lines.append(f"  [dim]Metabolism[/]  {v.metabolism_tpm:,.0f} tok/min   "
                 f"[dim]Evolution[/]  generation {v.generation}")
    adapt = "—" if v.adaptation is None else f"{v.adaptation:.0%}"
    lines.append(f"  [dim]Cells[/]       {v.cells} agents / {v.organs} organs   "
                 f"[dim]Adaptation[/]  {adapt}")
    lines.append(f"  [dim]Load[/]        {v.open_tasks} open tasks · "
                 f"{v.escalations} escalations · {v.approvals_pending} approvals pending")
    if v.verification is not None:
        vc = "green" if v.verification >= 60 else ("yellow" if v.verification >= 30 else "red")
        lines.append(f"  [dim]Verified[/]    [{vc}]{v.verification}%[/] of done work "
                     f"machine-checked ({v.verified_done} task(s))")
    if v.last_heartbeat:
        lines.append(f"  [dim]Last beat[/]   {v.last_heartbeat[:19].replace('T', ' ')} UTC")
    if v.notes:
        lines.append("")
        for n in v.notes:
            lines.append(f"  [italic dim]› {n}[/]")

    body = Text.from_markup("\n".join(lines))
    console.print(Panel(body, title=f"[bold]{cfg.name}[/] · vital signs",
                        border_style=color, padding=(1, 2)))


@app.command("population")
def population_cmd() -> None:
    """Read the ecosystem: carrying capacity, crowding, and selection pressure."""
    from rich.panel import Panel
    from rich.text import Text

    from .organism.population import PopulationDynamics, PopulationPolicy
    p, cfg, _roles, _reg, _bus, _tools = _load_all()
    pc = getattr(cfg, "population", None)
    # Read with whatever policy is configured (or sane defaults) so the reading
    # is informative even if enforcement is off.
    policy = PopulationPolicy(
        enabled=True,
        min_population=getattr(pc, "min_population", 3),
        min_per_organ=getattr(pc, "min_per_organ", 1),
        max_cull_fraction=getattr(pc, "max_cull_fraction", 0.34),
        min_cull_fraction=getattr(pc, "min_cull_fraction", 0.0),
        per_capita_daily_tokens=getattr(pc, "per_capita_daily_tokens", 0),
        allow_backfilled_niche_fire=getattr(pc, "allow_backfilled_niche_fire", True),
    )
    dyn = PopulationDynamics(p.db_path, policy,
                             daily_budget=int(cfg.tokens_per_day_global or 0))
    st = dyn.snapshot()
    enforced = bool(pc is not None and getattr(pc, "enabled", False))

    if st.capacity is None:
        cap_str = "[dim]unbounded[/] [dim](no token budget set → no carrying capacity)[/]"
        crowd_color, crowd = "cyan", "—"
    else:
        pct = int(round(100 * st.pressure))
        crowd_color = "red" if pct >= 90 else ("yellow" if pct >= 70 else "green")
        cap_str = f"{st.size} / ~{st.capacity} cells"
        crowd = f"{pct}% of carrying capacity"

    lines = [
        f"[bold]{st.size}[/] active cells across [bold]{len(st.by_organ)}[/] organs",
        "",
        f"  Carrying capacity   {cap_str}",
        f"  Crowding            [{crowd_color}]{crowd}[/]",
        f"  Selection pressure  cull ≤ [bold]{st.mortality_budget}[/] this period "
        f"[dim](density-dependent, {st.cull_fraction:.0%} of population)[/]",
        f"  Extinction floor    never below [bold]{st.floor}[/] cells; "
        f"≥{policy.min_per_organ} per organ",
        "",
        ("[green]✓ enforced[/] — fires run through these limits"
         if enforced else
         "[yellow]○ advisory only[/] — set population.enabled: true to enforce"),
    ]
    organs = ", ".join(f"{r}×{n}" for r, n in sorted(st.by_organ.items()))
    if organs:
        lines.append(f"\n  [dim]Organs:[/] {organs}")

    body = Text.from_markup("\n".join(lines))
    console.print(Panel(body, title=f"[bold]{cfg.name}[/] · population dynamics",
                        border_style=crowd_color, padding=(1, 2)))


@app.command("diversity")
def diversity_cmd() -> None:
    """Per-role genetic diversity and the adaptive mutation it drives."""
    from .organism.config import organism_config_from_company
    from .organism.diversity import (adaptive_mutation, fitness_stagnating,
                                     genome_diversity)
    p, cfg, _roles, _reg, _bus, _tools = _load_all()
    oc = organism_config_from_company(cfg)
    with connect(p.db_path) as c:
        roles = [r["role"] for r in c.execute(
            "SELECT DISTINCT role FROM genomes ORDER BY role"
        ).fetchall()]
    if not roles:
        console.print("[dim]No genomes yet — run the organism (or `ai-organism demo`) first.[/]")
        return

    table = Table(title=f"{cfg.name} · genetic diversity & adaptive mutation")
    for col in ("organ (role)", "pool", "diversity", "trend", "→ mutation"):
        table.add_column(col, overflow="fold")
    for role in roles:
        dr = genome_diversity(p.db_path, role)
        stagn = fitness_stagnating(p.db_path, role)
        prob, strength = adaptive_mutation(
            dr.diversity, base=oc.mutation_prob,
            lo=oc.mutation_prob_min, hi=oc.mutation_prob_max,
            target=oc.diversity_target, gain=oc.diversity_gain,
            stagnating=stagn, stagnation_boost=oc.stagnation_boost,
        )
        filled = int(round(dr.diversity * 10))
        bar = "█" * filled + "░" * (10 - filled)
        d_color = "red" if dr.diversity < 0.25 else ("yellow" if dr.diversity < 0.5 else "green")
        trend = "[red]plateau[/]" if stagn else "[green]climbing[/]"
        # Higher mutation = exploring (push to escape convergence).
        m_color = "red" if prob >= 0.8 else ("yellow" if prob >= 0.5 else "green")
        table.add_row(
            role, str(dr.genomes),
            f"[{d_color}]{bar}[/] {dr.diversity:.2f}",
            trend,
            f"[{m_color}]p={prob:.2f}[/] [dim]×{strength:.2f}[/]",
        )
    console.print(table)
    console.print("[dim]Low diversity / plateau → mutation rises (explore); "
                  "high diversity + climbing → mutation falls (exploit).[/]")


_NICHE_VERDICT = {
    "grow":     ("green", "▲ grow"),
    "steady":   ("cyan", "● steady"),
    "collapse": ("red", "▼ collapse"),
}


@app.command("niche")
def niche_cmd() -> None:
    """Read each role as an ecological niche — demand, throughput, and verdict."""
    from .organism.niche import NicheDynamics
    p, cfg, _roles, reg, _bus, _tools = _load_all()
    # Read with a force-enabled policy so the table is informative even when
    # speciation enforcement is off.
    dyn = NicheDynamics(paths=p, registry=reg,
                        policy=_niche_policy(cfg, force_enabled=True),
                        population=_population_dynamics(p, cfg))
    readings = dyn.assess()
    if not readings:
        console.print("[dim]No active roles — seed or demo a company first.[/]")
        return
    table = Table(title=f"{cfg.name} · niches (roles as species)")
    for col in ("organ (role)", "cells", "backlog", "/cell", "closed", "turns", "verdict"):
        table.add_column(col, overflow="fold")
    for r in readings:
        color, label = _NICHE_VERDICT.get(r.verdict, ("white", r.verdict))
        table.add_row(
            r.role, str(r.agents), str(r.backlog), f"{r.backlog_per_agent:.1f}",
            str(r.closed_recent), str(r.turns_recent), f"[{color}]{label}[/]",
        )
    console.print(table)
    enforced = bool(getattr(cfg, "speciation_enabled", False))
    console.print(
        ("[green]✓ speciation enforced[/] — run `ai-organism speciation run -p <period>`"
         if enforced else
         "[yellow]○ advisory only[/] — set speciation_enabled: true to let the org "
         "grow/retire by niche")
    )


@speciation_app.command("run")
def speciation_run(
    period: str = typer.Option(..., "--period", "-p", help="Period label, e.g. P0001"),
    apply: bool = typer.Option(False, "--apply", help="Execute the proposed actions."),
    fill: bool = typer.Option(False, "--fill",
                              help="After applying, hire+breed into any grown vacancies."),
) -> None:
    """Propose (and optionally apply) niche growth / retirement for a period."""
    from .organism.niche import NicheDynamics
    p, cfg, roles, reg, _bus, _tools = _load_all()
    if not getattr(cfg, "speciation_enabled", False):
        console.print("[yellow]speciation is disabled[/] — set "
                      "`speciation_enabled: true` in company.yaml first.")
        raise typer.Exit(code=1)
    dyn = NicheDynamics(paths=p, registry=reg, policy=_niche_policy(cfg),
                        population=_population_dynamics(p, cfg))
    actions = dyn.propose(period)
    if not actions:
        console.print("[dim]No niche actions proposed — every niche is steady.[/]")
        return
    if apply:
        actions = dyn.apply(period, actions)
    table = Table(title=f"Niche actions for {period}"
                  + ("" if apply else "  (proposed — re-run with --apply)"))
    for col in ("kind", "role", "detail"):
        table.add_column(col, overflow="fold")
    for a in actions:
        table.add_row(a.kind, a.role, a.detail)
    console.print(table)
    if apply and fill:
        core_caps = (cfg.memory.core_soft_cap, cfg.memory.core_hard_cap) if cfg.memory else None
        organism = None
        if getattr(cfg, "organism_enabled", False):
            from .organism import Organism, organism_config_from_company
            organism = Organism(paths=p, config=organism_config_from_company(cfg))
        filled = PromotionEngine(
            paths=p, registry=reg, role_templates=roles,
        ).fill_open_vacancies(carryover_enabled=cfg.memory_carryover_enabled,
                              core_caps=core_caps, organism=organism,
                              review_period_turns=cfg.review_period_turns)
        console.print(f"[green]✓[/] hired {len(filled)} into grown niches")


_EVO_TREND_CLI = {
    "improving": ("green", "▲", "Improving"),
    "flat": ("yellow", "▶", "Holding steady"),
    "declining": ("red", "▼", "Declining"),
    "insufficient": ("grey50", "·", "Too early to tell"),
}


@app.command("evolution-curve")
def evolution_cmd() -> None:
    """Show the evolution learning curve — mean genome fitness by generation."""
    from rich.panel import Panel
    from rich.text import Text

    from .evolution_curve import evolution_curve
    p = _paths()
    cur = evolution_curve(p.db_path)
    color, glyph, label = _EVO_TREND_CLI.get(cur["trend"], _EVO_TREND_CLI["insufficient"])

    rated = [pt for pt in cur["points"] if pt["mean_fitness"] is not None]
    lines: list[str] = []
    lines.append(f"[{color} bold]{glyph} {label}[/]   "
                 f"[dim]slope {cur['slope']:+.3f}/gen · "
                 f"{cur['generations']} generation(s)[/]")
    if cur["delta"] is not None and cur["generations"] > 1:
        lines.append(f"[dim]net change first→latest rated gen:[/] "
                     f"[{color}]{cur['delta'] * 100:+.0f}%[/]")
    lines.append("")
    if rated:
        width = 26
        for pt in cur["points"]:
            f = pt["mean_fitness"]
            if f is None:
                lines.append(f"  gen {pt['generation']:<3} [grey30]{'·' * width}[/]  [dim]unrated[/]")
                continue
            fill = round(width * max(0.0, min(1.0, f)))
            star = " [yellow]★[/]" if pt["generation"] == cur["best_generation"] else ""
            lines.append(f"  gen {pt['generation']:<3} "
                         f"[{color}]{'█' * fill}[/][grey30]{'░' * (width - fill)}[/]  "
                         f"{f * 100:.0f}%{star}")
        basis = ("recorded genome fitness" if cur["basis"] == "recorded"
                 else "projected from latest review scores")
        lines.append("")
        lines.append(f"  [dim]basis: {basis}[/]")
    else:
        lines.append("  [dim]No rated genomes yet. Run the org and a review period,[/]")
        lines.append("  [dim]then breed (promotion --fill) to grow the curve.[/]")

    console.print(Panel(Text.from_markup("\n".join(lines)),
                        title="[bold]Evolution[/] · learning curve",
                        border_style=color, padding=(1, 2)))


@app.command()
def replay(
    from_turn: int = typer.Option(..., "--from-turn", "-f",
                                  help="Replay starting at this turn id (inclusive)"),
    n: int = typer.Option(40, "--n",
                          help="Max turns + audit events to render"),
) -> None:
    """Print a chronological re-derivation of state from turn N forward.

    Reads `turns` and `audit_log` and renders them interleaved by timestamp,
    so the Founder can see what happened (which agent ran, what tools fired,
    what promotions/audits were applied) without rerunning anything.
    """
    p = _paths()
    with connect(p.db_path) as c:
        anchor = c.execute(
            "SELECT ts FROM turns WHERE id=?", (from_turn,)
        ).fetchone()
        if anchor is None:
            console.print(f"[red]no turn with id={from_turn}[/]")
            raise typer.Exit(1)
        anchor_ts = anchor["ts"]
        turns = c.execute(
            "SELECT id, ts, agent_id, prompt_tokens, output_tokens, "
            "duration_ms, backend, summary FROM turns "
            "WHERE id>=? ORDER BY id LIMIT ?",
            (from_turn, n),
        ).fetchall()
        events = c.execute(
            "SELECT id, ts, actor_id, event, detail FROM audit_log "
            "WHERE ts>=? ORDER BY ts, id LIMIT ?",
            (anchor_ts, n),
        ).fetchall()
    rows: list[tuple[str, str, str]] = []
    for t in turns:
        rows.append((t["ts"], "turn",
                     f"#{t['id']} {t['agent_id']} ({t['backend']}) "
                     f"toks={t['prompt_tokens']+t['output_tokens']} "
                     f"{t['duration_ms']}ms :: {(t['summary'] or '')[:120]}"))
    for e in events:
        payload = read_audit_payload(e["detail"])
        rendered = (
            json.dumps(payload, ensure_ascii=False)[:160]
            if isinstance(payload, dict) else (payload or "")[:160]
        )
        rows.append((e["ts"], f"audit/{e['event']}",
                     f"{e['actor_id'] or '-'} :: {rendered}"))
    rows.sort(key=lambda r: r[0])

    table = Table(title=f"Replay from turn {from_turn} ({anchor_ts})")
    for col in ("ts", "kind", "detail"):
        table.add_column(col, overflow="fold")
    for ts, kind, detail in rows[:n]:
        table.add_row(ts, kind, detail)
    console.print(table)


@app.command("demo")
def demo_cmd(
    generations: int = typer.Option(4, "--generations", "-g",
                                    help="How many genome generations to evolve."),
    reset: bool = typer.Option(False, "--reset",
                              help="Replace existing data in this folder with demo data."),
    launch: bool = typer.Option(False, "--web",
                               help="Open the dashboard as soon as the demo is built."),
) -> None:
    """Fast-forward a thriving, evolved demo organism so every view is alive.

    Populates a coherent company — generations of bred genomes with real lineage
    and rising fitness, finished work, a stream of life events and a climbing
    heartbeat — without needing an API key. Great for a first look or a demo.
    """
    from .demo import build_demo
    p = _paths()
    console.print("[cyan]breathing life into a demo organism…[/]")
    try:
        s = build_demo(p, generations=generations, reset=reset)
    except RuntimeError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1)
    console.print(
        f"  [green]✓[/] seeded [bold]{s.agents}[/] agents\n"
        f"  [green]✓[/] evolved [bold]{s.generations}[/] generations "
        f"([dim]{s.notes[0] if s.notes else ''}[/])\n"
        f"  [green]✓[/] [bold]{s.lifecycle_events}[/] life events · "
        f"[bold]{s.turns}[/] turns · [bold]{s.snapshots}[/] heartbeat samples"
    )
    from .vitals import compute_vitals
    cfg = CompanyConfig.load(p.company_yaml)
    v = compute_vitals(p.db_path, token_budget=int(cfg.tokens_per_day_global or 0))
    console.print(f"\n  Organism is [bold green]{v.state_label}[/] · "
                  f"vitality [bold]{v.vitality}%[/]\n")
    console.print("[dim]Next:[/] [bold]ai-organism web[/] then open "
                  "http://127.0.0.1:8765 — try the Organism, Evolution & Lineage tabs.")
    if launch:
        web(host="127.0.0.1", port=8765, reload=False, allow_remote=False)


# ---------------- web dashboard ----------------

@app.command()
def web(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8765, "--port", "-p"),
    reload: bool = typer.Option(False, "--reload",
                                help="Enable uvicorn auto-reload (dev)"),
    allow_remote: bool = typer.Option(False, "--allow-remote",
                                      help="Permit binding to a non-loopback host. "
                                           "Required for any host other than 127.0.0.1/localhost."),
) -> None:
    """Launch the Founder dashboard (FastAPI + HTMX, no node toolchain)."""
    try:
        import uvicorn  # noqa: F401
    except ImportError:
        console.print("[red]missing dependency[/]: install with "
                      "[bold]pip install 'ai-organism[dashboard]'[/] (fastapi + uvicorn).")
        raise typer.Exit(1)
    p = _paths()
    if not p.db_path.exists():
        console.print(f"[red]no AI Organism DB at {p.db_path}[/]. Run [bold]ai-organism init[/] first.")
        raise typer.Exit(1)
    if host not in ("127.0.0.1", "localhost", "::1") and not allow_remote:
        console.print(f"[red]refusing to bind {host}[/]: pass --allow-remote to "
                      "expose the dashboard beyond loopback. Set AI_ORGANISM_DASHBOARD_TOKEN "
                      "(or create data/.dashboard_token) and use HTTPS / a reverse proxy "
                      "in production.")
        raise typer.Exit(2)
    token_path = p.data_dir / ".dashboard_token"
    if os.environ.get("AI_ORGANISM_DASHBOARD_TOKEN", "").strip():
        console.print("[cyan]auth[/] enabled — token from AI_ORGANISM_DASHBOARD_TOKEN")
        console.print("    use header: [bold]Authorization: Bearer <token>[/]")
    elif token_path.exists():
        console.print(f"[cyan]auth[/] enabled — token at {token_path}")
        console.print("    use header: [bold]Authorization: Bearer <token>[/]")
    else:
        console.print("[yellow]auth disabled[/] (no AI_ORGANISM_DASHBOARD_TOKEN env var "
                      "and no data/.dashboard_token file). Fine on localhost; set one "
                      "before exposing the dashboard.")
    os.environ["AI_ORGANISM_ROOT"] = str(p.root)
    console.print(f"[cyan]dashboard[/] http://{host}:{port}/  (Ctrl+C to stop)")
    import uvicorn
    uvicorn.run("ai_organism.web.app:app", host=host, port=port, reload=reload, log_level="info")


@app.command("playground")
def playground_cmd(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8770, "--port", "-p"),
    root: Path = typer.Option(None, "--root",
                              help="Where tenant companies live (default ./playground)."),
    max_tenants: int = typer.Option(25, "--max-tenants",
                                    help="Hard cap on simultaneous companies."),
    ttl_hours: float = typer.Option(24.0, "--ttl-hours",
                                    help="Companies dissolve this long after creation."),
    backend: str = typer.Option("", "--backend",
                                help="LLM provider id each new tenant starts on. "
                                     "Empty (default): tenants start unconfigured "
                                     "and the setup guide walks each founder "
                                     "through connecting their own provider."),
    token_budget: int = typer.Option(25_000, "--token-budget",
                                     help="Per-tenant daily token budget."),
    allow_remote: bool = typer.Option(False, "--allow-remote",
                                      help="Permit binding to a non-loopback host."),
) -> None:
    """Host a multi-tenant public playground: visitors found their own
    AI Organism company from the browser — no CLI, no API key."""
    try:
        import uvicorn  # noqa: F401
    except ImportError:
        console.print("[red]missing dependency[/]: install with "
                      "[bold]pip install 'ai-organism[dashboard]'[/] (fastapi + uvicorn).")
        raise typer.Exit(1)
    if host not in ("127.0.0.1", "localhost", "::1") and not allow_remote:
        console.print(f"[red]refusing to bind {host}[/]: pass --allow-remote to expose "
                      "the playground beyond loopback (use HTTPS / a reverse proxy).")
        raise typer.Exit(2)
    if os.environ.get("AI_ORGANISM_DASHBOARD_TOKEN", "").strip():
        console.print("[yellow]warning[/]: AI_ORGANISM_DASHBOARD_TOKEN is set — it would "
                      "lock every visitor out of their tenant dashboard. The playground's "
                      "access model is the unguessable /join link; unset the token.")
    from .web.playground import build_playground
    pg_root = (root or Path.cwd() / "playground").resolve()
    application = build_playground(
        pg_root, max_tenants=max_tenants, ttl_hours=ttl_hours,
        backend=backend, token_budget=token_budget, showcase=True)
    console.print(f"[cyan]playground[/] http://{host}:{port}/playground  "
                  f"(tenants in {pg_root}, cap {max_tenants}, ttl {ttl_hours}h, "
                  f"backend {backend or 'founder-configured'}, + read-only tour company)")
    import uvicorn
    uvicorn.run(application, host=host, port=port, log_level="info")


# ---- CLI subgroups: role / estates / evolution / federation ----

role_app = typer.Typer(help="Role-template self-rewrite proposals.")
app.add_typer(role_app, name="role")

estates_app = typer.Typer(help="Memory-inheritance marketplace (estates).")
app.add_typer(estates_app, name="estates")

evolution_app = typer.Typer(help="KPI-driven org evolution (split/merge/new role).")
app.add_typer(evolution_app, name="evolution")

federation_app = typer.Typer(help="Cross-company AI Organism federation.")
app.add_typer(federation_app, name="federation")
federation_peer_app = typer.Typer(help="Manage federation peers.")
federation_app.add_typer(federation_peer_app, name="peer")

# ---- CLI subgroups: organism / genome / skill / playbook ----

organism_app = typer.Typer(help="Learning organism — skills, playbooks, breeding.")
app.add_typer(organism_app, name="organism")

genome_app = typer.Typer(help="Inspect role genomes (versioned role DNA).")
app.add_typer(genome_app, name="genome")

skill_app = typer.Typer(help="Inspect mined skill cards.")
app.add_typer(skill_app, name="skill")

playbook_app = typer.Typer(help="Inspect per-role playbooks.")
app.add_typer(playbook_app, name="playbook")


@organism_app.command("tick")
def organism_tick(
    period: str = typer.Argument(..., help="P####"),
) -> None:
    """Mine skills, refresh playbooks, and pre-breed genomes for open vacancies.

    Idempotent per (period, kind, target). Requires `organism_enabled: true`
    in company.yaml — otherwise the tick is a no-op with a note.
    """
    from .organism import Organism, organism_config_from_company
    p = _paths()
    cfg = CompanyConfig.load(p.company_yaml)
    org = Organism(paths=p, config=organism_config_from_company(cfg))
    report = org.tick(period)
    t = Table(title=f"organism.tick {period}")
    for col in ("metric", "value"):
        t.add_column(col)
    t.add_row("enabled", str(org.config.enabled))
    t.add_row("skills_mined", str(report.skills_mined))
    t.add_row("playbooks_updated", ", ".join(report.playbooks_updated) or "—")
    t.add_row("genomes_bred", ", ".join(str(i) for i in report.genomes_bred) or "—")
    if report.notes:
        t.add_row("notes", " | ".join(report.notes))
    console.print(t)


@organism_app.command("status")
def organism_status() -> None:
    """Show counts of genomes, skills, playbooks across roles."""
    p = _paths()
    with connect(p.db_path) as c:
        try:
            n_g = c.execute("SELECT COUNT(*) AS n FROM genomes").fetchone()["n"]
            n_g_active = c.execute(
                "SELECT COUNT(*) AS n FROM genomes WHERE status='active'"
            ).fetchone()["n"]
            n_s = c.execute(
                "SELECT COUNT(*) AS n FROM skill_cards WHERE status='active'"
            ).fetchone()["n"]
            n_p = c.execute("SELECT COUNT(*) AS n FROM playbooks").fetchone()["n"]
            n_a = c.execute(
                "SELECT COUNT(*) AS n FROM genome_assignments"
            ).fetchone()["n"]
        except Exception as e:  # noqa: BLE001
            console.print(f"[red]organism tables not initialized: {e}[/]")
            raise typer.Exit(1)
    t = Table(title="organism status")
    t.add_column("metric"); t.add_column("value")
    t.add_row("genomes (total / active)", f"{n_g} / {n_g_active}")
    t.add_row("skill_cards (active)", str(n_s))
    t.add_row("playbooks", str(n_p))
    t.add_row("agents on a genome", str(n_a))
    console.print(t)


@genome_app.command("list")
def genome_list(
    role: str = typer.Option(None, "--role"),
    status: str = typer.Option("active", "--status",
                                help="active|retired|all"),
) -> None:
    from .organism.genome import GenomeStore
    p = _paths()
    store = GenomeStore(p.db_path)
    rows: list = []
    if role:
        rows = store.by_role(role, status=(None if status == "all" else status))
    else:
        with connect(p.db_path) as c:
            roles = [r["role"] for r in c.execute(
                "SELECT DISTINCT role FROM genomes"
            ).fetchall()]
        for rl in roles:
            rows.extend(store.by_role(rl, status=(None if status == "all" else status)))
    if not rows:
        console.print("[dim](no genomes)[/]")
        return
    t = Table(title="Genomes")
    for col in ("id", "role", "gen", "status", "fitness", "uses",
                "parents", "created_ts"):
        t.add_column(col)
    for g in rows:
        t.add_row(str(g.id), g.role, str(g.generation), g.status,
                  "—" if g.fitness is None else f"{g.fitness:.2f}",
                  str(g.uses),
                  f"{g.parent_a}/{g.parent_b}", g.created_ts)
    console.print(t)


@genome_app.command("show")
def genome_show(genome_id: int = typer.Argument(...)) -> None:
    from .organism.genome import GenomeStore
    p = _paths()
    store = GenomeStore(p.db_path)
    g = store.get(genome_id)
    if g is None:
        console.print(f"[red]no such genome #{genome_id}[/]")
        raise typer.Exit(1)
    console.print(
        f"[bold]Genome #{g.id}[/] role={g.role} gen={g.generation} "
        f"status={g.status} fitness={g.fitness} uses={g.uses}\n"
        f"parents=({g.parent_a}, {g.parent_b}) created_ts={g.created_ts}\n"
        f"note={g.note or '—'}\n"
    )
    console.print(g.system_prompt)
    lin = store.lineage(g.id)
    if lin:
        console.print("\n[bold]Lineage edges[/]")
        for child, parent, kind in lin:
            arrow = "<-" if child == g.id else "->"
            other = parent if child == g.id else child
            console.print(f"  {g.id} {arrow} {other}  ({kind})")


@skill_app.command("list")
def skill_list(
    role: str = typer.Option(None, "--role"),
    n: int = typer.Option(20, "--n"),
) -> None:
    from .organism.skills import SkillStore
    p = _paths()
    cards = SkillStore(p.db_path).list(role=role, status="active", limit=n)
    if not cards:
        console.print("[dim](no skill cards)[/]")
        return
    t = Table(title="Skill cards (active)")
    for col in ("id", "role", "name", "fitness", "uses", "successes",
                "evidence", "source_task"):
        t.add_column(col, overflow="fold")
    for c in cards:
        t.add_row(str(c.id), c.role, c.name,
                  f"{c.fitness:.2f}", str(c.uses), str(c.successes),
                  (c.evidence_uri or "—")[:60],
                  c.source_task_id or "—")
    console.print(t)


@skill_app.command("show")
def skill_show(skill_id: int = typer.Argument(...)) -> None:
    from .organism.skills import SkillStore
    p = _paths()
    c = SkillStore(p.db_path).get(skill_id)
    if c is None:
        console.print(f"[red]no such skill #{skill_id}[/]")
        raise typer.Exit(1)
    console.print(
        f"[bold]Skill #{c.id}[/] {c.name} (role={c.role}, "
        f"fitness {c.fitness:.2f}, uses {c.uses}, successes {c.successes})\n"
        f"WHEN: {c.precondition}\n\n"
        f"STEPS:\n{c.steps}\n\n"
        f"evidence: {c.evidence_uri or '—'}\n"
        f"source: task={c.source_task_id} agent={c.source_agent_id}\n"
        f"created: {c.created_ts}  status: {c.status}"
    )


@playbook_app.command("show")
def playbook_show(role: str = typer.Argument(...)) -> None:
    from .organism.playbook import PlaybookStore
    p = _paths()
    pb = PlaybookStore(p.db_path).get(role)
    if pb is None:
        console.print(f"[dim](no playbook for {role})[/]")
        raise typer.Exit(1)
    console.print(f"[bold]{role} playbook[/] v{pb.version} ({pb.updated_ts})\n")
    console.print(pb.body_md)


@role_app.command("proposals")
def role_proposals_list(status: str = typer.Option(None, "--status",
                                                    help="filter: pending|approved|rejected")) -> None:
    """List role-template self-rewrite proposals."""
    from .org.role_proposals import list_proposals
    p = _paths()
    rows = list_proposals(p.db_path, status=status)
    if not rows:
        console.print("[dim](no proposals)[/]")
        return
    t = Table(title="Role proposals")
    for col in ("id", "ts", "agent_id", "role", "status", "rationale"):
        t.add_column(col)
    for r in rows:
        t.add_row(str(r.id), r.ts, r.agent_id or "—", r.role, r.status,
                  (r.rationale or "")[:60])
    console.print(t)


@role_app.command("approve")
def role_approve(proposal_id: int = typer.Argument(...),
                 note: str = typer.Option("", "--note")) -> None:
    """Approve a pending role proposal — writes the new yaml atomically."""
    from .org.role_proposals import ProposalError, approve_proposal
    p = _paths()
    try:
        approve_proposal(db_path=p.db_path, roles_dir=p.roles_dir,
                         proposal_id=proposal_id, decided_by="founder",
                         note=note or "")
    except ProposalError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1)
    console.print(f"[green]approved[/] role proposal #{proposal_id}")


@role_app.command("reject")
def role_reject(proposal_id: int = typer.Argument(...),
                note: str = typer.Option("", "--note")) -> None:
    """Reject a pending role proposal."""
    from .org.role_proposals import reject_proposal
    p = _paths()
    reject_proposal(db_path=p.db_path, proposal_id=proposal_id,
                    decided_by="founder", note=note or "")
    console.print(f"[yellow]rejected[/] role proposal #{proposal_id}")


@estates_app.command("list")
def estates_list(all_: bool = typer.Option(False, "--all",
                                            help="include adopted/sealed estates")) -> None:
    """List memory estates available for adoption."""
    from .org.estates import list_estates
    p = _paths()
    status = None if all_ else "available"
    rows = list_estates(p.db_path, status=status)
    if not rows:
        console.print("[dim](no estates)[/]")
        return
    t = Table(title="Memory estates")
    for col in ("id", "fired_agent_id", "role", "archived_ts", "status", "adopted_by"):
        t.add_column(col)
    for r in rows:
        t.add_row(str(r.id), r.fired_agent_id, r.role, r.archived_ts,
                  r.status, r.adopted_by or "—")
    console.print(t)


@estates_app.command("adopt")
def estates_adopt(estate_id: int = typer.Argument(...),
                  by: str = typer.Option(..., "--by", help="successor agent id"),
                  mode: str = typer.Option("full", "--mode",
                                            help="full|summary")) -> None:
    """Copy a fired predecessor's episodic log into a successor's memory."""
    from .org.estates import adopt_estate
    p = _paths()
    try:
        e, n = adopt_estate(db_path=p.db_path, paths=p, estate_id=estate_id,
                            by_agent_id=by, mode=mode)
    except ValueError as ex:
        console.print(f"[red]{ex}[/]")
        raise typer.Exit(1)
    console.print(f"[green]adopted[/] estate #{e.id} ({n} entries, mode={mode})")


@estates_app.command("seal")
def estates_seal(estate_id: int = typer.Argument(...),
                 reason: str = typer.Option("", "--reason")) -> None:
    """Seal an estate so no successor can adopt it."""
    from .org.estates import seal_estate
    p = _paths()
    e = seal_estate(db_path=p.db_path, estate_id=estate_id, reason=reason)
    if e is None:
        console.print(f"[red]no such estate #{estate_id}[/]")
        raise typer.Exit(1)
    console.print(f"[yellow]sealed[/] estate #{e.id}")


@evolution_app.command("run")
def evolution_run(period: str = typer.Argument(..., help="P####"),
                  apply: bool = typer.Option(False, "--apply",
                                              help="actually apply the actions")) -> None:
    """Propose (and optionally apply) KPI-driven org evolution actions."""
    from .org.evolution import EvolutionConfig, OrgEvolution
    p = _paths()
    cfg = CompanyConfig.load(p.company_yaml)
    ev_cfg = EvolutionConfig(
        enabled=cfg.evolution_enabled,
        max_span=cfg.evolution_max_span,
        min_span=cfg.evolution_min_span,
        merge_score_threshold=cfg.evolution_merge_score_threshold,
        new_role_score_threshold=cfg.evolution_new_role_score_threshold,
        roles_introducible=cfg.evolution_roles_introducible,
    )
    engine = OrgEvolution(paths=p, registry=OrgRegistry(p.db_path), config=ev_cfg)
    actions = engine.propose(period)
    if not actions:
        console.print("[dim](no evolution actions)[/]")
        return
    t = Table(title=f"Proposed evolution actions for {period}")
    for col in ("kind", "target", "detail"):
        t.add_column(col)
    for a in actions:
        t.add_row(a.kind, a.target_id or "—", (a.detail or "")[:80])
    console.print(t)
    if apply:
        applied = engine.apply(period, actions)
        console.print(f"[green]applied[/] {len(applied)} action(s)")


@federation_peer_app.command("add")
def federation_peer_add(name: str = typer.Option(..., "--name"),
                        url: str = typer.Option(..., "--url"),
                        token: str = typer.Option(..., "--token")) -> None:
    """Register a peer AI Organism company by base URL + bearer token."""
    from .org.federation import add_peer
    p = _paths()
    peer = add_peer(db_path=p.db_path, name=name, base_url=url, token=token)
    console.print(f"[green]added peer[/] #{peer.id} {peer.name} → {peer.base_url}")


@federation_peer_app.command("list")
def federation_peer_list() -> None:
    """List federation peers."""
    from .org.federation import list_peers
    p = _paths()
    rows = list_peers(p.db_path)
    if not rows:
        console.print("[dim](no peers)[/]")
        return
    t = Table(title="Federation peers")
    for col in ("id", "name", "base_url", "added_ts", "status"):
        t.add_column(col)
    for r in rows:
        t.add_row(str(r.id), r.name, r.base_url, r.added_ts, r.status)
    console.print(t)


@federation_app.command("send")
def federation_send_cli(peer_name: str = typer.Argument(...),
                        body: str = typer.Option(..., "--body"),
                        subject: str = typer.Option("Federated directive",
                                                     "--subject")) -> None:
    """Send a directive to a peer (Founder-initiated)."""
    from .org.federation import (FederationClient, get_peer,
                                  send_directive_via)
    p = _paths()
    peer = get_peer(p.db_path, peer_name)
    if peer is None:
        console.print(f"[red]no such peer: {peer_name}[/]")
        raise typer.Exit(1)
    try:
        client = FederationClient.httpx(peer)
    except RuntimeError as e:
        console.print(f"[red]{e}[/]")
        raise typer.Exit(1)
    try:
        outbox_id, request_id, payload = send_directive_via(
            db_path=p.db_path, peer=peer, body=body, subject=subject,
            client=client, sender_id=None,
        )
    except Exception as e:  # noqa: BLE001
        console.print(f"[red]transport error[/]: {e}")
        raise typer.Exit(1)
    if request_id is None:
        console.print(f"[red]peer rejected[/]: {payload}")
        raise typer.Exit(1)
    console.print(
        f"[green]sent[/] outbox #{outbox_id} → peer={peer_name} "
        f"request_id={request_id}"
    )


@federation_app.command("outbox")
def federation_outbox() -> None:
    """List recent federation_outbox rows."""
    p = _paths()
    with connect(p.db_path) as c:
        rows = c.execute(
            "SELECT o.id, o.ts, p.name AS peer, o.kind, o.status, o.request_id "
            "FROM federation_outbox o LEFT JOIN federation_peers p "
            "ON p.id = o.peer_id ORDER BY o.id DESC LIMIT 50"
        ).fetchall()
    if not rows:
        console.print("[dim](outbox empty)[/]")
        return
    t = Table(title="Federation outbox")
    for col in ("id", "ts", "peer", "kind", "status", "request_id"):
        t.add_column(col)
    for r in rows:
        t.add_row(str(r["id"]), r["ts"], r["peer"] or "—", r["kind"],
                  r["status"], r["request_id"] or "—")
    console.print(t)


@audit_app.command("verify")
def audit_verify(
    strict_after: int = typer.Option(
        0, "--strict-after",
        help="Treat unhashed rows with id > N as breaks (overrides company.yaml)."),
) -> None:
    """Verify the hash-chain integrity of the audit_log.

    A revolutionary product is one whose own logs cannot be quietly rewritten.
    This walks every row, recomputes the chain hash, and reports any break.
    Legacy/test-injected rows without hashes are reported but not treated as
    tampering — the verifier finds the next properly-hashed sub-chain and
    continues.

    With --strict-after=N (or `audit_strict_after_id` in company.yaml), any
    unhashed row beyond that id is treated as tampering — useful after
    `ai-organism audit anchor` to seal a deployment.
    """
    from .util import verify_audit_chain
    p = _paths()
    if strict_after == 0:
        try:
            cfg = CompanyConfig.load(p.company_yaml)
            strict_after = int(getattr(cfg, "audit_strict_after_id", 0) or 0)
        except Exception:
            strict_after = 0
    res = verify_audit_chain(p.db_path, strict_after_id=strict_after)
    if res["ok"]:
        console.print(
            f"[green]\u2713[/] audit log clean: {res['hashed']}/{res['total']} rows hashed"
            + (f" (strict_after_id={strict_after})" if strict_after else "")
        )
        return
    console.print(
        f"[red]\u2717[/] audit chain broken at id={res['broken_id']}: {res['reason']}"
    )
    raise typer.Exit(code=1)


@audit_app.command("anchor")
def audit_anchor(
    from_id: int = typer.Option(1, "--from-id", help="Start audit row id (inclusive)."),
    to_id: int = typer.Option(0, "--to-id", help="End audit row id (inclusive); 0=last."),
    sink: str = typer.Option("",  "--sink",
                              help="Optional file path to also write the root_hash."),
) -> None:
    """Publish a Merkle root over a range of audit rows.

    The root + range is recorded in `audit_anchors` and (optionally) a sink
    file. Publish the hex digest somewhere external (a tweet, a GitHub gist,
    the company status page, an L1 chain) so anyone can later detect a
    rewritten audit_log by re-deriving the same root and comparing.
    """
    from .util import merkle_root_audit, write_audit
    p = _paths()
    root, lo, hi = merkle_root_audit(p.db_path,
                                     from_id=from_id,
                                     to_id=(to_id or None))
    if hi == 0:
        console.print("[yellow]no hashed audit rows to anchor[/]")
        raise typer.Exit(0)
    sink_str = sink or ""
    with connect(p.db_path) as c:
        c.execute(
            "INSERT INTO audit_anchors (ts, from_id, to_id, root_hash, sink) "
            "VALUES (?, ?, ?, ?, ?)",
            (now_iso(), lo, hi, root, sink_str or None),
        )
        write_audit(c, event="audit.anchor", actor_id=None,
                    payload={"from_id": lo, "to_id": hi,
                             "root_hash": root, "sink": sink_str or None})
    if sink_str:
        try:
            Path(sink_str).write_text(
                f"AI Organism audit anchor\nrange: {lo}..{hi}\nroot:  {root}\n",
                encoding="utf-8",
            )
        except OSError as e:
            console.print(f"[yellow]anchor recorded in DB; sink write failed: {e}[/]")
    console.print(f"[green]\u2713[/] anchored {lo}..{hi}  root={root}")


# ---------- cost transparency ----------

@app.command("sleep")
def sleep_cmd(
    agent: str = typer.Option(None, "--agent", "-a",
                              help="Only this agent (default: everyone due)."),
    force: bool = typer.Option(False, "--force",
                               help="Ignore the interval / new-entry throttles."),
) -> None:
    """Run a memory-consolidation pass — let agents dream now."""
    from .agent.agent import Agent
    from .agent.sleep import SleepConsolidator, sleep_config_from_company
    from .llm.tiers import tier_specs_from_config
    p, cfg, roles, reg, _bus, _tools = _load_all()
    try:
        gw = build_gateway(None, db_path=p.db_path,
                           default_backend=cfg.default_backend,
                           tokens_per_day_global=cfg.tokens_per_day_global,
                           tier_specs=tier_specs_from_config(cfg))
    except Exception as e:  # noqa: BLE001
        console.print(f"[red]failed to build LLM gateway[/]: {e}")
        raise typer.Exit(1)
    knobs = sleep_config_from_company(cfg)
    knobs.pop("enabled", None)
    sleeper = SleepConsolidator(p, gw, company_name=cfg.name, **knobs)
    core_caps = (cfg.memory.core_soft_cap, cfg.memory.core_hard_cap) if cfg.memory else None

    async def _dream() -> list:
        out = []
        for rec in reg.all_active():
            if agent and rec.id != agent:
                continue
            rt = roles.get(rec.role)
            if rt is None:
                continue
            a = Agent.hydrate(p, rec, rt, core_caps=core_caps)
            out.append((rec, await sleeper.consolidate(a, force=force)))
        return out

    results = asyncio.run(_dream())
    if not results:
        console.print("[yellow]no matching active agents[/]")
        raise typer.Exit(1)
    table = Table(title="Sleep — memory consolidation")
    for col in ("agent", "outcome", "lessons kept"):
        table.add_column(col, overflow="fold")
    for rec, res in results:
        if res.skipped:
            table.add_row(rec.name, f"[dim]skipped — {res.skipped}[/]", "")
        else:
            table.add_row(
                rec.name,
                f"[cyan]💤 dreamed[/] ({res.entries} memories, {res.tokens} tok)",
                "\n".join(f"• {l}" for l in res.lessons) or "[dim](none kept)[/]",
            )
    console.print(table)


@app.command("briefing")
def briefing_cmd(
    force: bool = typer.Option(
        False, "--force",
        help="Compose a fresh briefing now, ignoring the daily throttle."),
    reply: str = typer.Option(
        None, "--reply",
        help="Send a reply to the latest briefing (a chat message the CEO "
             "acts on next turn)."),
) -> None:
    """The Founder's daily briefing — read it, or reply to steer the company."""
    from rich.markdown import Markdown
    from rich.panel import Panel
    from .briefing import Briefer, briefing_config_from_company
    from .llm.tiers import tier_specs_from_config
    p, cfg, _roles, reg, bus, _tools = _load_all()

    if reply is not None:
        agents = reg.all_active()
        if not agents:
            console.print("[red]no active agents to reply to[/]")
            raise typer.Exit(1)
        with connect(p.db_path) as c:
            row = c.execute("SELECT author_id, message_id FROM briefings "
                            "ORDER BY id DESC LIMIT 1").fetchone()
        to = (row["author_id"] if row and row["author_id"] else agents[0].id)
        in_reply_to = row["message_id"] if row else None
        mid = bus.send(sender_id=None, recipient_id=to, kind="chat",
                       subject="Re: 📰 Daily briefing", body=reply,
                       in_reply_to=in_reply_to)
        console.print(f"[green]✓ reply sent[/] to [bold]{to}[/] as message "
                      f"#{mid} — they will act on it next turn")
        return

    try:
        gw = build_gateway(None, db_path=p.db_path,
                           default_backend=cfg.default_backend,
                           tokens_per_day_global=cfg.tokens_per_day_global,
                           tier_specs=tier_specs_from_config(cfg))
    except Exception as e:  # noqa: BLE001
        console.print(f"[red]failed to build LLM gateway[/]: {e}")
        raise typer.Exit(1)
    knobs = briefing_config_from_company(cfg)
    knobs.pop("enabled", None)
    briefer = Briefer(p, gw, company_name=cfg.name, **knobs)
    res = asyncio.run(briefer.compose(force=force))
    if res.skipped:
        latest = briefer.latest()
        if latest is None:
            console.print(f"[yellow]no briefing yet[/] — {res.skipped}. "
                          "Use --force to compose one now.")
            raise typer.Exit(1)
        console.print(f"[dim]not due ({res.skipped}) — showing the latest, "
                      f"from {latest['ts'][:16]}. --force composes a fresh one.[/]")
        body, author = latest["body_md"], latest["author_id"]
    else:
        body, author = res.body, res.author_id
        if res.fallback:
            console.print("[yellow]narrative model unavailable — "
                          "delivered the fact sheet instead[/]")
    console.print(Panel(Markdown(body),
                        title=f"📰 Daily briefing — from {author or 'the CEO'}",
                        border_style="cyan"))
    console.print("[dim]steer the company: ai-organism briefing --reply "
                  '"..." (or reply in the dashboard Chat)[/]')


habitat_app = typer.Typer(
    help="The habitat — the real git repository this company maintains.")
app.add_typer(habitat_app, name="habitat")


@habitat_app.command("status")
def habitat_status() -> None:
    """Show the habitat config and each agent's working copy."""
    import os as _os
    from .agent.repo_tools import (habitat_config_dict, repo_name_from_remote,
                                   run_git)
    p, cfg, _roles, reg, _, _ = _load_all()
    hc = habitat_config_dict(cfg, p.db_path)
    if not hc.get("enabled") or not hc.get("remote"):
        console.print(
            "[yellow]no habitat configured[/] — set `habitat.enabled: true` "
            "and `habitat.remote:` in company.yaml to give the company a "
            "real repository to live in.")
        return
    if (hc.get("token") or "").strip():
        token_note = "✓ saved in Settings"
    elif _os.environ.get(hc.get("token_env") or "", ""):
        token_note = f"✓ {hc['token_env']}"
    else:
        token_note = f"✗ ({(hc['token_env'] or 'unset')} empty, none saved)"
    console.print(
        f"[bold]remote[/]        {hc['remote']}\n"
        f"[bold]github_repo[/]   {hc['github_repo'] or '(git-only mode)'}\n"
        f"[bold]default branch[/] {hc['default_branch']}   "
        f"[bold]work prefix[/] {hc['branch_prefix']}\n"
        f"[bold]push[/]          {'allowed (Founder approves each)' if hc['allow_push'] else 'disabled'}   "
        f"[bold]token[/] {token_note}"
    )
    repo_name = repo_name_from_remote(hc["remote"])

    async def _survey() -> list[tuple[str, str]]:
        rows = []
        for a in reg.all_active():
            repo = p.workspace_dir(a.id) / repo_name
            if not (repo / ".git").exists():
                rows.append((a.name, "[dim]no clone yet[/]"))
                continue
            ok, out = await run_git(["status", "--porcelain=v1", "--branch"],
                                    cwd=repo, timeout=hc["git_timeout"])
            if not ok:
                rows.append((a.name, f"[red]{out.splitlines()[0][:60]}[/]"))
                continue
            lines = out.splitlines()
            branch = lines[0].replace("## ", "") if lines else "?"
            dirty = len(lines) - 1
            state = f"{branch}" + (f" · [yellow]{dirty} changed file(s)[/]"
                                   if dirty > 0 else " · clean")
            rows.append((a.name, state))
        return rows

    table = Table(title=f"{cfg.name} · working copies of {repo_name}")
    for col in ("agent", "working copy"):
        table.add_column(col, overflow="fold")
    for name, state in asyncio.run(_survey()):
        table.add_row(name, state)
    console.print(table)


def _fix_prefix(pr_number: int) -> str:
    """Title tag every repair task for one PR carries — the attempt counter."""
    return f"[pr#{pr_number} fix"


def _ingest_red_prs_as_fix_tasks(
    p: Paths, reg: OrgRegistry, hc: dict, *,
    owner: str | None = None, transport=None,
) -> tuple[list[str], list[str]]:
    """The PR round-trip, with the loop breaker built in.

    For each open work-branch PR whose CI is FAILING, create one bounded
    repair task ("[pr#N fix a/max] …"). Three guards keep this from burning
    tokens forever: (1) at most ``habitat.max_fix_attempts`` fix tasks are
    EVER created per PR — after that the PR waits for the Founder; (2) no
    new fix task while a previous one for the same PR is still open;
    (3) only *failing* checks trigger — pending and green PRs are skipped.
    Returns (created_titles, notes).
    """
    from .agent.repo_tools import fetch_check_state, fetch_open_prs

    max_attempts = int(hc.get("max_fix_attempts", 2) or 0)
    if max_attempts <= 0:
        return ([], ["PR round-trip disabled (habitat.max_fix_attempts: 0)"])

    async def _survey():
        prs = await fetch_open_prs(hc, transport=transport)
        if isinstance(prs, str):
            return prs
        prefix = hc.get("branch_prefix") or "aiorg/"
        out = []
        for pr in prs:
            if pr["draft"] or not pr["head"].startswith(prefix):
                continue
            verdict = await fetch_check_state(hc, pr["sha"],
                                              transport=transport)
            if isinstance(verdict, dict) and verdict["state"] == "failure":
                out.append(pr)
        return out

    red = asyncio.run(_survey())
    if isinstance(red, str):
        return ([], [red])
    if not red:
        return ([], [])

    if owner is None:
        agents = reg.all_active()
        if not agents:
            return ([], ["no active agents to own fix tasks"])
        owner = agents[0].id
    tasks = TaskRegistry(p.db_path)
    created: list[str] = []
    notes: list[str] = []
    with connect(p.db_path) as c:
        prior = {
            pr["number"]: c.execute(
                "SELECT status FROM tasks WHERE title LIKE ?",
                (_fix_prefix(pr["number"]) + "%",),
            ).fetchall()
            for pr in red
        }
    for pr in red:
        tag = _fix_prefix(pr["number"])
        rows = prior[pr["number"]]
        attempts = len(rows)
        if any(r["status"] in ("open", "in_progress") for r in rows):
            notes.append(f"PR #{pr['number']}: fix attempt already in "
                         f"progress — not stacking another")
            continue
        if attempts >= max_attempts:
            notes.append(f"PR #{pr['number']}: {attempts}/{max_attempts} "
                         f"fix attempts exhausted — needs the Founder")
            continue
        title = (f"{tag} {attempts + 1}/{max_attempts}] "
                 f"{pr['title']}")[:200]
        tasks.create(
            title=title, creator_id=None, owner_id=owner,
            description=(
                f"CI is failing on PR #{pr['number']} "
                f"(branch {pr['head']}). Repair it on the SAME branch:\n"
                f"1. <tool_call>pr.feedback pr={pr['number']}</tool_call> "
                f"— read the failing checks and review comments (once).\n"
                f"2. repo.sync, then repo.branch name="
                f"{pr['head'].removeprefix(hc.get('branch_prefix') or 'aiorg/')}\n"
                f"3. Fix the cause, verify locally (tests), repo.commit, "
                f"repo.push — the PR updates itself. Do NOT open a new PR.\n"
                f"This is repair attempt {attempts + 1} of {max_attempts}; "
                f"after that the PR waits for the Founder.\n"
                f"PR: {pr['url']}"),
        )
        created.append(title)
    return (created, notes)


def _ingest_issues_as_tasks(p: Paths, reg: OrgRegistry, issues: list,
                            owner: str | None) -> tuple[int, str]:
    """Create a task per GitHub issue, skipping ones already ingested.

    Idempotence: an issue is "ingested" if any task title carries its
    `[gh#N]` tag. Returns (tasks_created, owner_id).
    """
    if owner is None:
        agents = reg.all_active()
        if not agents:
            console.print("[red]no active agents to own the tasks[/]")
            raise typer.Exit(1)
        owner = agents[0].id
    tasks = TaskRegistry(p.db_path)
    with connect(p.db_path) as c:
        existing = {r["title"] for r in c.execute("SELECT title FROM tasks")}
    made = 0
    for it in issues:
        title = f"[gh#{it['number']}] {it['title']}"[:200]
        if any(t.startswith(f"[gh#{it['number']}]") for t in existing):
            continue
        tasks.create(
            title=title, creator_id=None, owner_id=owner,
            description=(it["body"][:1500] + f"\n\nIssue: {it['url']}").strip(),
        )
        made += 1
    return made, owner


@habitat_app.command("issues")
def habitat_issues_cmd(
    n: int = typer.Option(10, "--n", help="How many open issues to list."),
    as_tasks: bool = typer.Option(
        False, "--as-tasks",
        help="Create a task per issue (skips issues already ingested)."),
    owner: str = typer.Option(
        None, "--owner",
        help="Task owner agent id (default: highest-ranked agent)."),
) -> None:
    """List the habitat repo's open GitHub issues — or turn them into tasks."""
    from .agent.repo_tools import fetch_issues, habitat_config_dict
    from .tasks import TaskRegistry
    p, cfg, _roles, reg, _, _ = _load_all()
    hc = habitat_config_dict(cfg, p.db_path)
    issues = asyncio.run(fetch_issues(hc, n=n))
    if isinstance(issues, str):
        console.print(f"[red]{issues}[/]")
        raise typer.Exit(1)
    if not issues:
        console.print(f"[dim]no open issues on {hc['github_repo']}[/]")
        return
    table = Table(title=f"Open issues · {hc['github_repo']}")
    for col in ("#", "title", "labels"):
        table.add_column(col, overflow="fold")
    for it in issues:
        table.add_row(f"#{it['number']}", it["title"], ",".join(it["labels"]))
    console.print(table)
    if not as_tasks:
        return
    made, owner = _ingest_issues_as_tasks(p, reg, issues, owner)
    console.print(f"[green]✓[/] created {made} task(s) for [bold]{owner}[/] "
                  f"({len(issues) - made} already ingested)")


@habitat_app.command("prs")
def habitat_prs_cmd(
    merge_green: bool = typer.Option(
        False, "--merge-green",
        help="Merge every open work-branch PR whose CI checks pass "
             "(needs habitat.allow_merge: true)."),
    fix_red: bool = typer.Option(
        False, "--fix-red",
        help="Turn failing work-branch PRs into bounded repair tasks "
             "(capped by habitat.max_fix_attempts)."),
    owner: str = typer.Option(
        None, "--owner", help="Agent id to own --fix-red repair tasks."),
) -> None:
    """List the habitat repo's open PRs and their CI verdicts — or land the
    green ones and queue repairs for the red ones. `maintain` opens PRs, CI
    reviews them, this merges/repairs them: the full pipeline with no human
    code review."""
    from .agent.repo_tools import (fetch_check_state, fetch_open_prs,
                                   habitat_config_dict, merge_pr_gated)
    from .util import write_audit
    p, cfg, _roles, _reg, _, _ = _load_all()
    hc = habitat_config_dict(cfg, p.db_path)
    prs = asyncio.run(fetch_open_prs(hc))
    if isinstance(prs, str):
        console.print(f"[red]{prs}[/]")
        raise typer.Exit(1)
    if not prs:
        console.print(f"[dim]no open PRs on {hc['github_repo']}[/]")
        return
    prefix = hc.get("branch_prefix") or "aiorg/"

    async def _survey() -> list[tuple[dict, dict | str]]:
        out = []
        for pr in prs:
            out.append((pr, await fetch_check_state(hc, pr["sha"])))
        return out

    table = Table(title=f"Open PRs · {hc['github_repo']}")
    for col in ("#", "title", "branch", "checks"):
        table.add_column(col, overflow="fold")
    surveyed = asyncio.run(_survey())
    color = {"success": "green", "failure": "red", "pending": "yellow"}
    for pr, verdict in surveyed:
        if isinstance(verdict, str):
            checks = f"[red]{verdict[:60]}[/]"
        else:
            c = color.get(verdict["state"], "dim")
            checks = f"[{c}]{verdict['state']}[/] · {verdict['detail']}"
        table.add_row(f"#{pr['number']}", pr["title"], pr["head"], checks)
    console.print(table)
    if fix_red:
        made, roundtrip_notes = _ingest_red_prs_as_fix_tasks(p, _reg, hc,
                                                             owner=owner)
        for t in made:
            console.print(f"[yellow]⟳[/] fix task: {t}")
        for note in roundtrip_notes:
            console.print(f"[dim]{note}[/]")
        if not made and not roundtrip_notes:
            console.print("[dim]no failing work-branch PRs to repair.[/]")
    if not merge_green:
        return
    merged = 0
    for pr, verdict in surveyed:
        if not pr["head"].startswith(prefix):
            continue
        if isinstance(verdict, str) or verdict["state"] not in ("success", "none"):
            continue
        ok, msg, _pr = asyncio.run(merge_pr_gated(hc, pr["number"]))
        if ok:
            merged += 1
            with connect(p.db_path) as c:
                write_audit(c, event="habitat.pr.merged", actor_id=None,
                            payload={"repo": hc.get("github_repo"),
                                     "pr": pr["number"], "branch": pr["head"],
                                     "url": pr["url"]})
            console.print(f"[green]✓[/] {msg}")
        else:
            console.print(f"[yellow]skipped #{pr['number']}[/]: {msg}")
    console.print(f"[bold]{merged}[/] PR(s) merged."
                  if merged else "[dim]nothing merged.[/]")


economy_app = typer.Typer(
    help="Energy economy — balances, bounties, starvation.")
app.add_typer(economy_app, name="economy")


@economy_app.callback(invoke_without_command=True)
def economy_main(ctx: typer.Context) -> None:
    """Show every agent's energy balance (default subcommand)."""
    if ctx.invoked_subcommand is not None:
        return
    p, cfg, _roles, reg, _, _ = _load_all()
    ledger = _economy_ledger(p, cfg, force=True)
    assert ledger is not None
    threshold = float(cfg.economy.starvation_threshold)
    by_id = {b.agent_id: b for b in ledger.balances()}
    agents = reg.all_active()
    table = Table(title=f"{cfg.name} · energy economy"
                        + ("" if cfg.economy.enabled else "  (not enforced)"))
    for col in ("agent", "role", "balance", "earned", "burned", "state"):
        table.add_column(col, overflow="fold")
    for a in agents:
        b = by_id.get(a.id)
        bal = b.balance if b else float(cfg.economy.seed_energy)
        earned = b.earned if b else 0.0
        burned = b.burned if b else 0.0
        if bal < threshold:
            state = "[red]☠ starving[/]"
        elif bal < 0:
            state = "[yellow]▼ hungry[/]"
        else:
            state = "[green]● fed[/]"
        table.add_row(a.name, a.role, f"{bal:,.0f}", f"{earned:,.0f}",
                      f"{burned:,.0f}", state)
    console.print(table)
    if not cfg.economy.enabled:
        console.print(
            "[dim]economy.enabled: false — balances are informative only. "
            "Enable it in company.yaml to make turns cost energy, bounties "
            "pay, and starvation feed selection.[/]")


@economy_app.command("grant")
def economy_grant(
    agent_id: str = typer.Argument(..., help="Agent id to feed."),
    amount: int = typer.Argument(..., help="Energy (tokens) to grant."),
) -> None:
    """Founder grant: feed an agent energy directly."""
    p, cfg, _roles, reg, _, _ = _load_all()
    if reg.get(agent_id) is None:
        console.print(f"[red]no such agent[/]: {agent_id}")
        raise typer.Exit(1)
    ledger = _economy_ledger(p, cfg, force=True)
    assert ledger is not None
    ledger.grant(agent_id, amount=amount)
    console.print(f"[green]✓[/] granted {amount:,} energy to [bold]{agent_id}[/] "
                  f"(balance {ledger.balance(agent_id):,.0f})")


@app.command("tiers")
def tiers_cmd() -> None:
    """Model tiers — which brain each rank thinks on, and what it costs."""
    from .llm.tiers import tier_for, tier_specs_from_config
    p, cfg, roles, reg, _, _ = _load_all()
    specs = tier_specs_from_config(cfg)
    if not specs:
        console.print(
            "[yellow]no model tiers configured[/] — every agent uses the "
            "default backend. Add a `model_tiers:` list to company.yaml "
            "to give ranks different brains.")
        return
    agents = reg.all_active()
    by_tier: dict[str, list] = {}
    for a in agents:
        rt = roles.get(a.role)
        spec = tier_for(specs, rank=a.rank,
                        role_tier=getattr(rt, "model_tier", "") or "" if rt else "")
        by_tier.setdefault(spec.name if spec else "(default)", []).append(a)
    with connect(p.db_path) as c:
        spend_rows = c.execute(
            "SELECT COALESCE(tier, '(default)') AS tier, "
            "SUM(prompt_tokens+output_tokens) AS tokens, COUNT(*) AS turns "
            "FROM turns WHERE date(ts)=date('now') GROUP BY COALESCE(tier, '(default)')"
        ).fetchall()
    spend = {r["tier"]: (int(r["tokens"] or 0), int(r["turns"] or 0)) for r in spend_rows}
    t = Table(title="Model tiers (brain size vs. energy)")
    for col in ("tier", "provider/model", "ranks", "×cost", "agents", "tokens today", "energy today"):
        t.add_column(col)
    prev_rank = 0
    for s in specs:
        cells = by_tier.get(s.name, [])
        tok, _turns = spend.get(s.name, (0, 0))
        band = f"{prev_rank + 1}–{s.max_rank}" if s.max_rank > prev_rank else "(pinned only)"
        t.add_row(
            s.name, f"{s.provider}/{s.model or '(default)'}", band,
            f"{s.cost_multiplier:g}", ", ".join(a.name for a in cells) or "—",
            f"{tok:,}", f"{int(tok * s.cost_multiplier):,}",
        )
        prev_rank = max(prev_rank, s.max_rank)
    uncovered = by_tier.get("(default)", [])
    tok, _turns = spend.get("(default)", (0, 0))
    if uncovered or tok:
        t.add_row("(default)", "settings/env backend", f">{prev_rank}", "1",
                  ", ".join(a.name for a in uncovered) or "—", f"{tok:,}", f"{tok:,}")
    console.print(t)


@app.command("costs")
def costs(
    days: int = typer.Option(7, "--days", "-d", help="Window of days to summarise."),
) -> None:
    """Per-agent and per-day token usage. The board needs this on a dashboard."""
    p = _paths()
    with connect(p.db_path) as c:
        per_agent = c.execute(
            "SELECT a.name AS agent, COUNT(*) AS turns, "
            "SUM(t.prompt_tokens) AS prompt, SUM(t.output_tokens) AS output "
            "FROM turns t JOIN agents a ON a.id=t.agent_id "
            "WHERE date(t.ts) >= date('now', ?) "
            "GROUP BY a.id ORDER BY (SUM(t.prompt_tokens)+SUM(t.output_tokens)) DESC",
            (f"-{int(days)} days",),
        ).fetchall()
        per_day = c.execute(
            "SELECT date(ts) AS day, COUNT(*) AS turns, "
            "SUM(prompt_tokens+output_tokens) AS tokens "
            "FROM turns WHERE date(ts) >= date('now', ?) "
            "GROUP BY date(ts) ORDER BY day DESC",
            (f"-{int(days)} days",),
        ).fetchall()
    t1 = Table(title=f"Tokens per agent (last {days}d)")
    for col in ("agent", "turns", "prompt", "output", "total"):
        t1.add_column(col)
    for r in per_agent:
        total = (r["prompt"] or 0) + (r["output"] or 0)
        t1.add_row(r["agent"], str(r["turns"]), str(r["prompt"] or 0),
                   str(r["output"] or 0), str(total))
    console.print(t1)
    t2 = Table(title=f"Tokens per day (last {days}d)")
    for col in ("day", "turns", "tokens"):
        t2.add_column(col)
    for r in per_day:
        t2.add_row(r["day"], str(r["turns"]), str(r["tokens"] or 0))
    console.print(t2)


@app.command("deliverables")
def deliverables_cmd(
    task: str = typer.Option(None, "--task", "-t", help="Only this task's deliverables."),
    limit: int = typer.Option(50, "--limit", "-n", help="Max rows."),
) -> None:
    """Files your company shipped — frozen at task closure. Also on the dashboard (Deliverables)."""
    p = _paths()
    from .tasks.artifacts import ArtifactStore
    store = ArtifactStore(p.db_path, p.deliverables_dir)
    arts = store.list(task_id=task, limit=limit)
    if not arts:
        console.print("[yellow]no deliverables yet[/] — agents attach files by closing "
                      "tasks with [bold]artifacts=<workspace paths>[/]")
        return
    task_ids = sorted({a.task_id for a in arts})
    with connect(p.db_path) as c:
        titles = {
            r["id"]: r["title"]
            for r in c.execute(
                "SELECT id, title FROM tasks WHERE id IN (%s)"
                % ",".join("?" for _ in task_ids),
                tuple(task_ids),
            ).fetchall()
        }
    t = Table(title="Deliverables")
    for col in ("file", "task", "size", "when", "path"):
        t.add_column(col)
    for a in arts:
        t.add_row(a.name, (titles.get(a.task_id) or a.task_id)[:48],
                  f"{a.size_bytes:,} B", a.created_ts[:19],
                  str(p.deliverables_dir / a.stored_path))
    console.print(t)


@app.command("publish")
def publish_cmd(
    task_id: str = typer.Argument(..., help="Task whose deliverables to ship."),
    target: str = typer.Argument(..., help="Publish target name (company.yaml publish_targets)."),
    files: str = typer.Option("", "--files",
                              help="Comma-separated deliverable names (default: all)."),
) -> None:
    """Ship a done task's frozen deliverables to a publish target yourself.

    Same pipeline as the agents' `task.publish` tool — a folder copy or a
    webhook POST, audited as `deliverable.published`. Founder-invoked, so
    even untrusted webhook targets are allowed here.
    """
    from .agent.publish_tools import _task_publish, publish_targets_list
    from .agent.tools import ToolContext
    p, cfg, _roles, _reg, _, _ = _load_all()
    targets = publish_targets_list(cfg)
    for t in targets:  # the Founder typing the command IS the consent
        t["trusted"] = True
    ctx = ToolContext(agent_id="founder", paths=p,
                      tasks=TaskRegistry(p.db_path), publish_targets=targets)
    res = asyncio.run(_task_publish(ctx, {"task": task_id, "target": target,
                                          "files": files}))
    console.print(("[green]✓[/] " if res.ok else "[red]✗[/] ") + res.output)
    if not res.ok:
        raise typer.Exit(1)


# ---------- founder ground-truth eval ----------

founder_app = typer.Typer(help="Founder ground-truth signal (writes kpis(founder_eval)).")
app.add_typer(founder_app, name="founder")


@founder_app.command("eval")
def founder_eval(
    agent_id: str = typer.Argument(..., help="Agent id (UUID)."),
    period: str = typer.Option(..., "--period", "-p", help="Period label, e.g. P0001"),
    score: float = typer.Option(..., "--score", "-s",
                                help="Founder score in [-1.0, 1.0]."),
    note: str = typer.Option("", "--note", "-n", help="Optional rationale."),
) -> None:
    """Record a founder evaluation that flows into the composite score.

    The composite already weighs ``founder_eval`` (set ``company.yaml ->
    founder_eval`` weight > 0 to enable it). This is the human-in-the-loop
    correction signal: the founder rewards or penalises an agent regardless
    of peer scores or KPI gaming.
    """
    from .util import write_audit
    s = max(-1.0, min(1.0, float(score)))
    p = _paths()
    with connect(p.db_path) as c:
        row = c.execute("SELECT 1 FROM agents WHERE id=?", (agent_id,)).fetchone()
        if row is None:
            console.print(f"[red]unknown agent_id {agent_id}[/]")
            raise typer.Exit(code=1)
        c.execute(
            "INSERT INTO kpis (agent_id, period, metric, value) "
            "VALUES (?, ?, 'founder_eval', ?)",
            (agent_id, period, s),
        )
        write_audit(
            c, event="founder.eval", actor_id=None,
            payload={"agent_id": agent_id, "period": period,
                     "score": s, "note": note[:200]},
        )
    console.print(
        f"[green]\u2713[/] founder_eval recorded: agent={agent_id} period={period} score={s:+.2f}"
    )


# ---------- HITL approval queue ----------

approval_app = typer.Typer(help="Human-in-the-loop tool-call approvals.")
app.add_typer(approval_app, name="approval")


@approval_app.command("list")
def approval_list(
    pending_only: bool = typer.Option(True, "--pending/--all"),
) -> None:
    """List queued tool-call approvals."""
    p = _paths()
    with connect(p.db_path) as c:
        sql = ("SELECT id, ts, agent_id, tool, args_json, status, decided_ts "
               "FROM tool_approvals ")
        if pending_only:
            sql += "WHERE status='pending' "
        sql += "ORDER BY id DESC LIMIT 100"
        rows = c.execute(sql).fetchall()
    if not rows:
        console.print("[dim](no approvals)[/]")
        return
    t = Table(title="Tool approvals")
    for col in ("id", "ts", "agent", "tool", "args", "status"):
        t.add_column(col)
    for r in rows:
        args_short = (r["args_json"] or "")[:60]
        t.add_row(str(r["id"]), r["ts"], r["agent_id"][:8],
                  r["tool"], args_short, r["status"])
    console.print(t)


def _decide_approval(approval_id: int, decision: str, note: str) -> None:
    from .util import write_audit
    assert decision in ("approved", "denied")
    p = _paths()
    with connect(p.db_path) as c:
        row = c.execute(
            "SELECT id, agent_id, tool, status, args_json FROM tool_approvals WHERE id=?",
            (approval_id,),
        ).fetchone()
        if row is None:
            console.print(f"[red]no approval {approval_id}[/]")
            raise typer.Exit(code=1)
        if row["status"] != "pending":
            console.print(f"[yellow]approval {approval_id} already {row['status']}[/]")
            return
        c.execute(
            "UPDATE tool_approvals SET status=?, decided_ts=?, decided_by='founder', "
            "decision_note=? WHERE id=?",
            (decision, now_iso(), note[:500], approval_id),
        )
        write_audit(
            c, event=f"approval.{decision}", actor_id=None,
            payload={"approval_id": approval_id, "agent_id": row["agent_id"],
                     "tool": row["tool"], "note": note[:200]},
        )
    # Tell the agent: an approved call only runs if it re-issues with these
    # exact args, and idle-skip would never schedule it without new mail.
    from .agent.hitl import notify_decision
    notify_decision(
        bus=MessageBus(p.db_path), agent_id=row["agent_id"],
        approval_id=approval_id, tool=row["tool"], decision=decision,
        args_json=row["args_json"] or "", note=note,
    )
    console.print(f"[green]\u2713[/] approval {approval_id} {decision}")


@approval_app.command("approve")
def approval_approve(
    approval_id: int = typer.Argument(...),
    note: str = typer.Option("", "--note", "-n"),
) -> None:
    """Approve a queued tool call."""
    _decide_approval(approval_id, "approved", note)


@approval_app.command("deny")
def approval_deny(
    approval_id: int = typer.Argument(...),
    note: str = typer.Option("", "--note", "-n"),
) -> None:
    """Deny a queued tool call."""
    _decide_approval(approval_id, "denied", note)


# ---------- backup / restore ----------

@app.command("backup")
def backup_cmd(
    out: Path = typer.Option(..., "--to", "-o", help="Output .sqlite path."),
) -> None:
    """Make a consistent online snapshot of the AI Organism DB (uses VACUUM INTO)."""
    p = _paths()
    out = out.resolve()
    if out.exists():
        raise typer.BadParameter(f"refusing to overwrite existing file: {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    with connect(p.db_path) as c:
        # VACUUM INTO requires no open transaction. connect() is autocommit.
        c.execute(f"VACUUM INTO '{str(out).replace(chr(39), chr(39)*2)}'")
    console.print(f"[green]✓[/green] backup written to {out}")


@app.command("restore")
def restore_cmd(
    src: Path = typer.Option(..., "--from", "-i", help="Source .sqlite snapshot."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't prompt for confirmation."),
) -> None:
    """Replace the live AI Organism DB with a backup snapshot.

    The current DB is renamed to data/ai_organism.db.before-restore.<ts>; never deleted.
    """
    p = _paths()
    src = src.resolve()
    if not src.exists():
        raise typer.BadParameter(f"backup not found: {src}")
    # Quick sanity check: is it a sqlite file with the agents table?
    try:
        with connect(src) as c:
            c.execute("SELECT 1 FROM agents LIMIT 1").fetchone()
    except Exception as exc:
        raise typer.BadParameter(f"file at {src} does not look like an AI Organism DB: {exc}")
    if not yes:
        ok = typer.confirm(f"Replace {p.db_path} with {src}? (live DB will be moved aside)")
        if not ok:
            console.print("[yellow]aborted[/yellow]")
            raise typer.Exit(1)
    if p.db_path.exists():
        backup_aside = p.db_path.with_suffix(
            p.db_path.suffix + f".before-restore.{now_iso().replace(':', '').replace('-', '')}"
        )
        p.db_path.rename(backup_aside)
        console.print(f"existing DB moved aside → {backup_aside}")
    import shutil
    shutil.copy2(src, p.db_path)
    console.print(f"[green]✓[/green] restored DB from {src}")


def main() -> None:
    app()


if __name__ == "__main__":
    main()

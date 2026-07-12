"""Demo builder — fast-forward a believable, thriving organism in one call.

A fresh company reads as ``dormant``: empty charts, no lineage, a blank canvas.
That undersells everything the dashboard can show. ``build_demo`` populates a
coherent, *already-lived* organism — several generations of evolved genomes with
real lineage and rising fitness, a backlog of finished work, a stream of life
events, and a climbing heartbeat — so every view is immediately compelling.

It composes the real stores (so audit rows, genome lineage and fitness are
genuine, not faked) but writes turns/messages/tasks/snapshots with controlled
timestamps so the result looks like ~45 minutes of a healthy company's life.
Deterministic given a seed; offline; no LLM required.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .bootstrap import seed_default_org, seed_genesis_genomes, write_defaults
from .config import load_role_templates
from .db import connect, init_db
from .org import OrgRegistry
from .organism.genome import GenomeStore
from .util import now_iso, write_audit

# Tables the demo owns and may reset (everything that makes up a company's life).
_RESETTABLE = (
    "audit_log", "turns", "messages", "tasks", "kpis", "reviews",
    "genomes", "genome_lineage", "genome_assignments", "organism_events",
    "vacancies", "promotion_events", "scheduler_state", "vitals_snapshots",
    "agents",
)


@dataclass
class DemoSummary:
    generations: int = 0
    genomes: int = 0
    agents: int = 0
    lifecycle_events: int = 0
    turns: int = 0
    snapshots: int = 0
    notes: list[str] = field(default_factory=list)


def _has_company(db_path: Path) -> bool:
    with connect(db_path) as c:
        return c.execute("SELECT 1 FROM agents LIMIT 1").fetchone() is not None


def _is_demo(db_path: Path) -> bool:
    with connect(db_path) as c:
        row = c.execute(
            "SELECT value FROM runtime_state WHERE key='demo'"
        ).fetchone()
    return bool(row and row["value"] == "1")


def _reset(db_path: Path) -> None:
    with connect(db_path) as c:
        for t in _RESETTABLE:
            try:
                c.execute(f"DELETE FROM {t}")
            except Exception:
                pass


def build_demo(
    paths,
    *,
    generations: int = 4,
    reset: bool = False,
    now: datetime | None = None,
    seed: int = 7,
) -> DemoSummary:
    """Populate ``paths`` with a thriving, evolved demo organism.

    Raises ``RuntimeError`` if a *non-demo* company already exists and ``reset``
    is False, to avoid clobbering real data.
    """
    rng = random.Random(seed)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    generations = max(1, min(8, int(generations)))

    paths.ensure()
    if not paths.company_yaml.exists():
        write_defaults(paths.roles_dir, paths.company_yaml, paths.prompts_dir)
    init_db(paths.db_path)

    if _has_company(paths.db_path):
        if not (reset or _is_demo(paths.db_path)):
            raise RuntimeError(
                "this directory already holds a company. Re-run with --reset to "
                "replace it with demo data, or run `ai-organism demo` in a fresh folder."
            )
        _reset(paths.db_path)

    summary = DemoSummary(generations=generations)
    roles = load_role_templates(paths.roles_dir)
    reg = OrgRegistry(paths.db_path)
    name_to_id = seed_default_org(paths, reg, roles)   # real hires → 'hire' audits
    summary.agents = len(name_to_id)
    seed_genesis_genomes(paths, roles)
    store = GenomeStore(paths.db_path)

    agent_ids = list(name_to_id.values())
    with connect(paths.db_path) as c:
        agent_roles = {
            r["id"]: r["role"]
            for r in c.execute("SELECT id, role FROM agents").fetchall()
        }
    roles_present = sorted(set(agent_roles.values()))
    # Evolve the few roles that carry the most agents for a rich lineage tree.
    role_counts: dict[str, int] = {}
    for r in agent_roles.values():
        role_counts[r] = role_counts.get(r, 0) + 1
    evolve_roles = sorted(roles_present, key=lambda r: -role_counts[r])[:4]

    # ---- evolution: breed each chosen role across generations -------------
    def _fit(gen: int) -> float:
        base = 0.42 + gen * (0.34 / max(1, generations))
        return max(0.2, min(0.96, base + rng.uniform(-0.03, 0.03)))

    latest_per_role: dict[str, int] = {}
    for role in evolve_roles:
        canonical = store.canonical(role)
        prev_layer = [canonical.id] if canonical else []
        if canonical is not None:
            store.record_outcome(canonical.id, _fit(0))
        for gen in range(1, generations + 1):
            # 2 children early (branching), tapering to 1 at the top.
            n_children = 2 if gen < generations else 1
            new_layer: list[int] = []
            for _ in range(n_children):
                pa = prev_layer[0] if prev_layer else None
                pb = (prev_layer[1] if len(prev_layer) > 1 else None)
                child = store.create(
                    role=role,
                    sections={
                        "focus": f"Gen-{gen} {role}: compound what worked.",
                        "principles": ["Ship small, verify before claiming."],
                        "heuristics": [f"Lesson distilled at generation {gen}."],
                    },
                    generation=gen, parent_a=pa, parent_b=pb,
                    note=f"bred at P{gen:04d}",
                )
                store.record_outcome(child.id, _fit(gen))
                new_layer.append(child.id)
            prev_layer = new_layer
            with connect(paths.db_path) as c:
                write_audit(c, event="organism.breed", actor_id=None,
                            payload={"role": role, "period": f"P{gen:04d}",
                                     "child_id": new_layer[-1]})
        if prev_layer:
            latest_per_role[role] = prev_layer[-1]

    # Assign each agent the freshest genome of its role, so the roster + canvas
    # show a real generation and the runtime would run the evolved DNA.
    for aid, role in agent_roles.items():
        gid = latest_per_role.get(role)
        if gid is not None:
            store.assign(aid, gid)
    summary.genomes = len(store.by_role(evolve_roles[0])) if evolve_roles else 0

    # ---- KPIs across review periods (rising composite) --------------------
    with connect(paths.db_path) as c:
        for gen in range(1, generations + 1):
            period = f"P{gen:04d}"
            for aid in agent_ids:
                val = max(0.2, min(0.95, 0.5 + gen * 0.07 + rng.uniform(-0.05, 0.05)))
                c.execute(
                    "INSERT INTO kpis (agent_id, period, metric, value) VALUES (?,?,?,?)",
                    (aid, period, "composite", round(val, 3)),
                )

    # ---- activity: turns over the last ~45 minutes ------------------------
    summaries = [
        "Drafted the implementation plan and split it into tasks.",
        "Reviewed a teammate's output and left evidence-backed notes.",
        "Closed a verification task; attached the passing run.",
        "Escalated a blocker with a concrete proposed fix.",
        "Refined the product brief from founder feedback.",
        "Mined a reusable skill from a high-scoring task.",
    ]
    n_turns = 56
    with connect(paths.db_path) as c:
        for i in range(n_turns):
            # newest turns are most recent; cluster a few in the last 2 min for pulse
            mins_ago = (0.4 * i) if i < 6 else (2 + (i - 6) * 0.8)
            ts = (now - timedelta(minutes=mins_ago)).isoformat(timespec="microseconds")
            aid = agent_ids[i % len(agent_ids)]
            ptok = rng.randint(400, 1400)
            otok = rng.randint(120, 700)
            c.execute(
                "INSERT INTO turns (ts, agent_id, prompt_tokens, output_tokens, "
                "duration_ms, backend, summary) VALUES (?,?,?,?,?,?,?)",
                (ts, aid, ptok, otok, rng.randint(600, 5200), "demo",
                 rng.choice(summaries)),
            )
    summary.turns = n_turns

    # ---- messages: directives in, collaboration across, one escalation ----
    with connect(paths.db_path) as c:
        ceo = agent_ids[0]
        def msg(sender, recipient, kind, subject, body, mins):
            ts = (now - timedelta(minutes=mins)).isoformat(timespec="microseconds")
            c.execute(
                "INSERT INTO messages (ts, sender_id, recipient_id, kind, subject, body) "
                "VALUES (?,?,?,?,?,?)",
                (ts, sender, recipient, kind, subject, body),
            )
        msg(None, ceo, "directive", "Founder directive",
            "Plan and ship a Chrome extension that summarizes PDFs.", 44)
        for i in range(1, min(len(agent_ids), 7)):
            msg(agent_ids[i - 1], agent_ids[i], "message", "handoff",
                "Passing you the next slice — details inside.", 40 - i * 3)
        msg(agent_ids[min(3, len(agent_ids) - 1)], None, "escalation",
            "Need a decision", "Two viable designs; which do we back?", 6)

    # ---- tasks: a healthy done:open ratio drives vitality -----------------
    tnow = now_iso()
    with connect(paths.db_path) as c:
        def task(title, status, owner, mins):
            import uuid
            tid = uuid.uuid4().hex[:12]
            ts = (now - timedelta(minutes=mins)).isoformat(timespec="microseconds")
            c.execute(
                "INSERT INTO tasks (id, owner_id, creator_id, title, status, priority, "
                "created_ts, updated_ts) VALUES (?,?,?,?,?,?,?,?)",
                (tid, owner, None, title, status, 5, ts, ts),
            )
        done_titles = [
            "Define extension manifest & permissions", "Build PDF text extractor",
            "Wire summarize() to the model", "Add options page",
            "Write unit tests for parser", "Handle large-PDF chunking",
            "Draft store listing copy", "Set up CI", "Add error states",
            "Implement caching layer", "Accessibility pass", "Telemetry opt-in",
        ]
        for i, t in enumerate(done_titles):
            task(t, "done", agent_ids[i % len(agent_ids)], 50 - i * 2)
        for i, t in enumerate(["Polish summary formatting", "Localize UI",
                                "Beta feedback triage", "Pricing experiment"]):
            task(t, "open", agent_ids[i % len(agent_ids)], 8 - i)

    # ---- a little drama: a promotion and a fire ---------------------------
    with connect(paths.db_path) as c:
        write_audit(c, event="promotion.applied", actor_id=None,
                    payload={"period": f"P{generations:04d}",
                             "agent_id": agent_ids[1], "kind": "promote"})
    # Fire the lowest-ranked agent (keeps stability high; adds a life event).
    with connect(paths.db_path) as c:
        low = c.execute(
            "SELECT id FROM agents WHERE status='active' ORDER BY rank DESC LIMIT 1"
        ).fetchone()
    if low is not None:
        reg.fire(low["id"], reason="consistently low review scores")

    # ---- heartbeat: a rising vitality trace over the last ~40 min ---------
    n_snap = 44
    with connect(paths.db_path) as c:
        for i in range(n_snap):
            mins_ago = (n_snap - i) * 0.9
            ts = (now - timedelta(minutes=mins_ago)).isoformat(timespec="microseconds")
            frac = i / (n_snap - 1)
            vitality = int(round(52 + 31 * frac + rng.uniform(-2, 2)))
            vitality = max(0, min(100, vitality))
            pulse = round(0.6 + 1.6 * frac + rng.uniform(-0.1, 0.1), 3)
            metab = round(900 + 4200 * frac + rng.uniform(-150, 150), 1)
            c.execute(
                "INSERT INTO vitals_snapshots (ts, state, vitality, pulse_bpm, "
                "metabolism_tpm, stress, generation) VALUES (?,?,?,?,?,?,?)",
                (ts, "thriving" if vitality >= 75 else "steady", vitality,
                 max(0.0, pulse), max(0.0, metab), rng.randint(0, 12), generations),
            )
    summary.snapshots = n_snap

    # mark as demo so re-running is friendly, and count life events
    with connect(paths.db_path) as c:
        c.execute(
            "INSERT INTO runtime_state (key, value) VALUES ('demo','1') "
            "ON CONFLICT(key) DO UPDATE SET value='1'"
        )
        summary.lifecycle_events = c.execute(
            "SELECT COUNT(*) FROM audit_log WHERE event IN "
            "('hire','fire','organism.breed','promotion.applied','genome.create')"
        ).fetchone()[0]
    summary.notes.append(f"evolved {len(evolve_roles)} role(s) across "
                         f"{generations} generations")
    return summary

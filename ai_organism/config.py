"""Config schemas. The Founder's `company.yaml` and per-role YAMLs deserialize here."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator


class Authority(BaseModel):
    can_assign_to: list[str] = Field(default_factory=list)
    can_review: list[str] = Field(default_factory=list)
    can_propose_promotion: bool = False
    can_hire: bool = False
    can_fire: bool = False
    budget_tokens_per_day: int = 50_000


class RoleTemplate(BaseModel):
    role: str
    rank: int = Field(ge=1, le=10)
    system_prompt_template: str
    authority: Authority = Field(default_factory=Authority)
    tools: list[str] = Field(default_factory=list)
    kpis: list[str] = Field(default_factory=list)
    description: str = ""
    # What this role produces, what it leaves to others, and when it is done.
    # Goes into the agent's prompt. "" = the shipped brief (agent/briefs.py).
    brief: str = ""
    # Pin this role to a named model tier (see CompanyConfig.model_tiers),
    # overriding the rank-band assignment. "" = use the rank band.
    model_tier: str = ""

    @field_validator("tools")
    @classmethod
    def _expand_globs(cls, v: list[str]) -> list[str]:
        return v


class SchedulerWeights(BaseModel):
    """Scoring weights for `Scheduler.pick_next`. All non-negative floats."""
    urgency: float = 1.0
    rank_inverse: float = 0.5
    staleness: float = 0.8
    pinned: float = 5.0


class PromotionThresholds(BaseModel):
    """Cutoffs for the promote/demote/fire engine. 0 ≤ t2 ≤ t1 ≤ promote ≤ 1."""
    promote: float = 0.75
    demote: float = 0.30
    fire: float = 0.20


class CompositeWeights(BaseModel):
    """Weights for the composite score. Renormalized over the components present.

    `founder_eval` defaults to 0.0 to preserve legacy composites; for a
    business-grade deployment the Founder should set this >= 0.30.
    """
    outcomes: float = 0.40
    manager_review: float = 0.25
    peer_review: float = 0.20
    reports_growth: float = 0.15
    founder_eval: float = 0.0


class PopulationDynamicsConfig(BaseModel):
    """Ecosystem rules that keep selection from driving the company extinct.

    Firing is real selection, but it runs inside a carrying capacity (set by the
    daily token budget), against an extinction floor, and with density-dependent
    mortality (fierce when crowded, relaxed when there's energy headroom). See
    ``ai_organism.organism.population``.

    Enabled by default for real companies; the low-level ``PromotionEngine`` is
    only governed when the CLI/cycle passes this in, so raw-selection unit tests
    are unaffected.
    """
    enabled: bool = True
    # Hard extinction floor: never fire below this many active cells.
    min_population: int = 3
    # Never fire the last `min_per_organ` cells of any single role.
    min_per_organ: int = 1
    # Density-dependent mortality cap (fraction of population) at full crowding
    # and at zero crowding respectively.
    max_cull_fraction: float = 0.34
    min_cull_fraction: float = 0.0
    # Per-capita daily token cost used to derive carrying capacity from the
    # budget. 0 = estimate from recent turns.
    per_capita_daily_tokens: int = 0
    # Only fire when fitter breeding stock exists to regenerate the niche.
    require_regeneration: bool = False
    # Permit firing the last cell of a role when the flow backfills it (every
    # promotion-engine fire opens a vacancy that the cycle re-hires with a
    # freshly bred cell). Default True: without it, a 1-cell-per-role org —
    # like the default seed — can never fire anyone and selection stops.
    allow_backfilled_niche_fire: bool = True


class ModelTier(BaseModel):
    """One rung of the cognitive ladder — a rank band bound to a model.

    Agents whose rank falls inside the band (rank <= ``max_rank``, bands
    sorted ascending) make their LLM calls on this provider/model instead of
    the default backend. ``cost_multiplier`` is the metabolic weight of a
    token from this brain (a frontier token costs more energy than a local
    one) — consumed by the economy and any per-tier accounting.
    """
    name: str
    provider: str
    model: str = ""
    base_url: str = ""
    max_rank: int = Field(default=10, ge=1, le=10)
    cost_multiplier: float = 1.0


class HabitatConfig(BaseModel):
    """A real git repository the organism lives in (see agent/repo_tools.py).

    Each agent clones ``remote`` into its own sandboxed workspace and works
    the loop: sync → branch → edit (fs.*) → verify → commit → push → PR.
    Pushing and PR-opening are HITL-gated tools; pushes are restricted to
    ``branch_prefix`` branches and never force. ``remote`` may be a local
    path, in which case the whole git loop works offline (no GitHub API).
    """
    enabled: bool = False
    # Git URL (https://github.com/owner/repo.git) or a local path.
    remote: str = ""
    default_branch: str = "main"
    # Work branches are created (and only ever pushed) under this prefix.
    branch_prefix: str = "aiorg/"
    # "owner/repo" for the GitHub API (PRs, issues). Empty = git-only mode.
    github_repo: str = ""
    # Env var holding the GitHub token. Read at call time, never stored.
    token_env: str = "GITHUB_TOKEN"
    # Override for GitHub Enterprise.
    api_base: str = "https://api.github.com"
    git_timeout_seconds: float = 120.0
    # 0 = full clone; >0 = shallow clone depth.
    clone_depth: int = 0
    diff_max_bytes: int = 60_000
    allow_push: bool = True
    # ---- merge pipeline ----
    # When True, `pr.merge` can land a work-branch PR onto the default branch
    # WITHOUT a Founder code review — the reviewer is the repo's CI: unless
    # `merge_require_checks` is off, every check on the PR head must be green.
    # Off by default: turning it on is the Founder's one-time consent.
    allow_merge: bool = False
    # GitHub merge method: merge | squash | rebase.
    merge_method: str = "squash"
    # Refuse pr.merge while checks are pending or failing. When the repo has
    # no CI at all, the merge proceeds but says so in its output.
    merge_require_checks: bool = True
    # ---- PR round-trip (red PR → bounded fix task) ----
    # How many fix tasks may EVER be spawned for one PR. This is the loop
    # breaker: a PR that stays red after this many repair attempts stops
    # consuming tokens and waits for the Founder. 0 disables the round-trip.
    max_fix_attempts: int = 2


class PublishTarget(BaseModel):
    """One place finished work can be published to (see agent/publish_tools.py).

    ``kind='folder'`` copies a task's frozen deliverables into ``path`` —
    a docs folder, a shared drive, a static-site directory. ``kind='webhook'``
    POSTs them as JSON to ``url`` (Slack/Discord/Notion/your own endpoint);
    webhook targets are refused unless ``trusted: true``, so configuring the
    URL *and* marking it trusted is the Founder's standing consent.
    """
    name: str
    kind: str = "folder"          # folder | webhook
    path: str = ""                # folder kind: destination directory
    url: str = ""                 # webhook kind: POST endpoint
    token_env: str = ""           # webhook kind: env var with a bearer token
    trusted: bool = False         # webhook kind: allow without escalation
    # Cap on inline text content sent to a webhook (bytes, per publish).
    max_inline_bytes: int = 100_000


class EconomyConfig(BaseModel):
    """The internal energy economy (see ai_organism/organism/economy.py).

    Turns burn energy (tokens × model-tier cost multiplier), verified work
    earns it (task bounties), and running dry is a survival problem. Opt-in:
    it adds selection pressure, so existing companies are unaffected until
    the Founder turns it on.
    """
    enabled: bool = False
    # Energy every agent is granted the first time the ledger sees it.
    seed_energy: int = 20_000
    # Bounty applied to a founder-created task when none is given. 0 = none.
    default_founder_bounty: int = 0
    # Below this balance an agent is starving → fire candidate at the period
    # close (still filtered through population dynamics).
    starvation_threshold: int = -10_000
    # Whether starvation feeds the promotion engine's fire list.
    starvation_enabled: bool = True


class MemoryCaps(BaseModel):
    core_soft_cap: int = 4_000
    core_hard_cap: int = 8_000


class CompanyConfig(BaseModel):
    name: str = "AI Organism Co."
    mission: str = "Configurable AI company."
    product_brief: str = "Domain-agnostic. The Founder will issue directives."
    review_period_turns: int = 50
    # LLM provider used when none is saved in the dashboard Settings and no
    # AI_ORGANISM_BACKEND env var is set. Empty = unconfigured: the dashboard
    # walks the Founder through connecting a provider (/welcome).
    default_backend: str = ""
    data_dir: str = "data"

    # Autonomous period close. When True (default), the scheduler closes each
    # completed review period as it rolls over: collect KPIs → finalize
    # composites → promotion/demotion/fire (population-guarded) → organism
    # tick (skills/playbooks/breeding, if organism_enabled) → fill vacancies →
    # speciation (if speciation_enabled). Set False to drive the cycle
    # manually via `ai-organism review run` / `promotion run` / `organism tick`.
    auto_cycle_enabled: bool = True

    # Schedule agents that have no unread messages and no open tasks. False
    # (default) skips them so an idle company doesn't burn tokens on paid
    # no-op turns; send a directive (or assign a task) to wake agents up.
    schedule_idle_agents: bool = False

    # Memory marketplace. When False, archive() does NOT open an estate row.
    memory_marketplace_enabled: bool = False

    # Org evolution. When False, OrgEvolution.propose() returns [].
    evolution_enabled: bool = False
    evolution_max_span: int = 7
    evolution_min_span: int = 0
    evolution_merge_score_threshold: float = 0.40
    evolution_new_role_score_threshold: float = 0.85
    evolution_roles_introducible: bool = False

    # Speciation / niche dynamics. When False, NicheDynamics.propose() returns [].
    # Grow a role into unmet demand (gated by carrying capacity) and retire a
    # role whose niche has collapsed. See ai_organism/organism/niche.py.
    speciation_enabled: bool = False
    # Grow when backlog per cell ≥ this (and total backlog ≥ the floor below).
    niche_backlog_per_agent_grow: float = 3.0
    niche_min_backlog_grow: int = 3
    # A niche is "collapsed" after this long with no backlog/throughput/turns.
    niche_idle_window_minutes: int = 1440
    # Only retire a role that still has at least this many (idle) cells.
    niche_collapse_min_agents: int = 1

    # Operational tunables (override per company.yaml).
    scheduler_weights: SchedulerWeights = Field(default_factory=SchedulerWeights)
    promotion_thresholds: PromotionThresholds = Field(default_factory=PromotionThresholds)
    composite_weights: CompositeWeights = Field(default_factory=CompositeWeights)
    population: PopulationDynamicsConfig = Field(default_factory=PopulationDynamicsConfig)
    economy: EconomyConfig = Field(default_factory=EconomyConfig)
    habitat: HabitatConfig = Field(default_factory=HabitatConfig)
    memory: MemoryCaps = Field(default_factory=MemoryCaps)

    # Where finished work can be shipped OUT of data/deliverables — folders
    # and webhooks agents may publish to via `task.publish`.
    publish_targets: list[PublishTarget] = Field(default_factory=list)

    # What a thousand tokens cost you (USD) — used by the Economy dashboard
    # to price the organism's metabolism in real money. 0 hides $ figures.
    price_per_1k_tokens: float = 0.0

    # Outcomes signal — return None when an agent has fewer than this many
    # closed (done|abandoned) tasks in the period. Recommended: 3+. Default 1
    # preserves legacy behavior.
    min_outcome_tasks: int = 1

    # Composite "insufficient signal" — require at least this many present
    # components or composite is None (no promote/fire). Recommended: 2.
    # Default 1 preserves legacy behavior.
    min_composite_components: int = 1

    # ---- Model tiers (brain size vs. energy) ----
    # Route each agent's LLM calls to a model matching its rank: the CEO can
    # think on a frontier model while interns run on a cheap/local one — and a
    # promotion literally upgrades the agent's brain. Empty list (default) =
    # every agent uses the single default backend (legacy). Role templates
    # may pin a tier by name via `model_tier:`. Tier API keys resolve like
    # the Settings page: saved dashboard key (same provider) → provider env.
    model_tiers: list[ModelTier] = Field(default_factory=list)

    # Global per-day token budget. 0 disables.
    tokens_per_day_global: int = 0

    # Backend circuit breaker. 0 disables. After N consecutive failures the
    # gateway raises BackendTrippedError for `circuit_breaker_cooldown_seconds`.
    max_consecutive_failures: int = 0
    # How long (seconds) the breaker stays tripped before allowing a retry.
    circuit_breaker_cooldown_seconds: float = 60.0

    # When True, fill_open_vacancies seeds the new agent's core memory from
    # the fired predecessor's archived memory (truncated to soft cap).
    memory_carryover_enabled: bool = False

    # Dashboard auth. When "auto" (default), token enforcement is enabled iff
    # a token is configured — the AI_ORGANISM_DASHBOARD_TOKEN env var or a
    # data/.dashboard_token file. Set to "off" to never enforce.
    dashboard_auth: str = "auto"

    # ---- Business-grade hardening ----

    # Ground-truth gate. The scheduler refuses to start when the
    # composite is configured to be self-graded (founder_eval weight == 0
    # AND min_composite_components < 2) unless this is True. Forces the
    # Founder to acknowledge the trust model.
    allow_self_grading: bool = False

    # Audit-chain strictness. Rows with id > this value with a
    # NULL hash are treated as broken by `verify_audit_chain`. Set to the
    # max(id) at deploy time so legacy rows are tolerated but no future
    # row can sneak in unhashed.
    audit_strict_after_id: int = 0

    # `role.propose` self-rewrite cannot grant tools outside this
    # allow-list. Defaults are conservative; high-impact tools (shell,
    # federation, role.propose itself, memory.adopt) are excluded so an
    # agent cannot escalate its own privilege via Founder-typo.
    tools_self_grantable: list[str] = Field(
        default_factory=lambda: [
            "memory.*", "message.*", "task.*", "review.*",
            "founder.escalate", "founder.reply", "fs.read", "fs.list",
            "repo.*", "pr.*", "lint.*", "tests.*", "habitat.*",
            "web.search", "web.fetch",
        ]
    )

    # HITL approval gate. When True (default), tools whose
    # registration sets `requires_approval=True` (shell.exec*, federation.send,
    # role.propose, memory.adopt) are parked in `tool_approvals` until the
    # Founder approves. Set to False only in trusted automation environments.
    hitl_enabled: bool = True

    # Federation hardening. When True, every inbound directive
    # MUST carry an X-AI-ORGANISM-Signature header that HMACs the body with the
    # peer's shared secret. Bearer-token auth alone is rejected.
    federation_hmac_required: bool = False
    # Hard cap on inbound federation directive bodies (bytes).
    federation_max_body_bytes: int = 64 * 1024
    # Default per-peer rate (requests/min) when a peer row has 0/NULL.
    federation_default_rate_per_min: int = 60

    # Async jobs. When False, `shell.exec` and `federation.send`
    # always run inline (legacy behavior). When True, callers can request
    # `background=true` and the scheduler drains them via the jobs worker.
    jobs_enabled: bool = True

    # Verifiable outcomes. When True, `task.close status=done`
    # requires `evidence=<uri>` unless the task was created with
    # `allow_no_evidence=true` (founder-only). Default False keeps the
    # baseline KPI behavior; turn on once your packs emit evidence URIs.
    evidence_required: bool = False

    # ---- Automated verification (objective outcomes) ----
    # When a task carries a `verify_cmd` (authored at task.create), closing
    # it 'done' runs that command in the owner's workspace: pass → the task
    # is auto-evaluated (evaluator 'verifier:auto'), fail → the close is
    # refused so the owner iterates. Self-authored checks (creator == owner)
    # still gate the close but earn no eval credit — the sibling-verification
    # anti-gaming rule holds.
    auto_verify_enabled: bool = True
    verify_timeout_seconds: float = 60.0
    # argv[0] basename allowlist for verifier commands. Argv-only execution
    # (no shell), so pipes/redirects/chaining never apply. Shells (sh, bash,
    # cmd, powershell) are deliberately excluded — allowing them would make
    # the allowlist meaningless.
    verify_allowed_commands: list[str] = Field(
        default_factory=lambda: [
            "python", "python3", "pytest", "node", "npm", "npx",
            "go", "cargo", "make",
        ]
    )

    # ---- Deep work (task-focused turns) ----
    # A normal turn is a small loop (max_steps rounds, ~800 tokens each) — right
    # for triage, wrong for real engineering. When an agent OWNS an open or
    # in-progress task, its turn becomes a deep-work session: a longer tool
    # loop with a bigger per-round token budget, so it can edit → run → verify
    # end-to-end instead of shipping one thin slice per turn. The loop still
    # ends early the moment the agent stops emitting tool calls, so cost only
    # scales with work actually done.
    deep_work_enabled: bool = True
    deep_work_max_steps: int = 16
    # Room for one reply. 2000 tokens cut ordinary source files in half.
    deep_work_max_tokens: int = 8000
    # Same, for turns without a task of their own.
    turn_max_tokens: int = 4000
    # How much of one tool result the agent sees. Longer results keep their
    # beginning and end and say how much was left out.
    tool_output_max_chars: int = 12_000
    # An agent that owns open tasks but gets nothing done for this many turns in
    # a row is set aside until something changes (mail, a new or updated task),
    # and its manager is told. 0 = keep scheduling it.
    stall_turns: int = 2

    # ---- Deliverables (task artifacts) ----
    # Closing a task 'done' with `artifacts=<paths>` freezes those workspace
    # files into data/deliverables/<task_id>/ where the Founder reads and
    # downloads them (dashboard → Work / Deliverables). Caps are per close.
    artifact_max_bytes: int = 2_000_000
    artifact_max_count: int = 10

    # ---- Shell tools ----
    # Master switch for `shell.exec` (all modes, foreground and background).
    # Role grants and the HITL approval gate still apply when True. Set False
    # on any deployment where the "Founder" is not the machine's operator —
    # e.g. a public playground, where each visitor founds (and approves for)
    # their own company but must not run code on the host.
    #
    # This also covers everything else that starts a program on this machine for
    # the company: task verification, tests.run, and signing in through a local
    # command-line tool (the claude-cli and codex-cli providers).
    shell_tools_enabled: bool = True
    # Programs agents may start without asking each time (bare names only;
    # `python -m pip` still asks). Not a sandbox: see agent/shell_policy.py.
    # Set to [] to approve every command yourself.
    shell_auto_approve: list[str] = Field(
        default_factory=lambda: ["python", "python3", "pytest", "node"]
    )
    # Closing a task that delivers code requires a successful run of that code
    # (or its tests) after its last change.
    run_before_done: bool = True

    # ---- Web research tools ----
    # Read-only public-web access for agents (`web.search`, `web.fetch`),
    # gated per-role by the `tools:` globs (grant "web.*"). Fetched content
    # is size-capped, defanged (embedded tool-calls cannot execute) and
    # wrapped in an <untrusted> envelope.
    web_tools_enabled: bool = True
    web_fetch_max_bytes: int = 500_000
    web_fetch_timeout_seconds: float = 20.0
    # Optional hard allowlist of hostnames ("example.com" also covers
    # docs.example.com). Empty = any public host.
    web_allowed_domains: list[str] = Field(default_factory=list)
    # SSRF guard: refuse URLs whose host resolves to loopback / private /
    # link-local addresses. Keep True anywhere the dashboard or other
    # internal services are reachable from this machine.
    web_block_private_addresses: bool = True
    # Optional SearxNG-compatible JSON search endpoint. Empty = built-in
    # DuckDuckGo HTML search (no API key needed).
    web_search_endpoint: str = ""

    # ---- Sleep & dreams (memory consolidation) ----
    # When the scheduler runs out of work, agents whose episodic log has
    # grown enough get a small "dream" LLM pass that distills durable
    # lessons into their core memory (see ai_organism/agent/sleep.py).
    # Bounded by the interval + new-entry throttles below; disable to make
    # idle strictly free.
    sleep_enabled: bool = True
    sleep_min_new_entries: int = 8
    sleep_interval_minutes: float = 360.0
    sleep_max_lessons: int = 3
    sleep_max_entries: int = 60
    # Model tier to dream on ("" = the default backend) — name a cheap tier
    # so consolidation never burns frontier tokens.
    sleep_tier: str = ""

    # ---- Daily Founder briefing ----
    # Once per interval (given enough activity), the CEO composes a morning
    # report — shipped work, org changes, health, and everything blocked on
    # the Founder — and delivers it as a chat message the Founder can reply
    # to; the CEO acts on the reply next turn. See ai_organism/briefing.py.
    briefing_enabled: bool = True
    briefing_interval_hours: float = 24.0
    # Skip the briefing when fewer turns than this happened since the last
    # one (nothing worth waking the Founder for).
    briefing_min_turns: int = 5
    # Model tier to write the briefing on ("" = the default backend).
    briefing_tier: str = ""

    # ---- The Learning Organism ---------------------------------------------
    # When True, agents run on a per-role *Genome* (an evolving system prompt
    # made of structured sections), inherit a per-role *Playbook* updated
    # each period from verified outcomes, and have access to *SkillCards*
    # crystallized from past successes. Vacancies are filled by *breeding*
    # (crossover + mutation) from the top-fitness genomes of the same role.
    # Default False so existing tests/seeds are unaffected.
    organism_enabled: bool = False
    # Probability of applying a mutation operator after crossover (0..1).
    # Mutation is deterministic given the seed — this is just the gate.
    organism_mutation_prob: float = 0.7
    # How many top skill cards to inject into the agent prompt.
    organism_skill_top_k: int = 3
    # How many skill cards a generated playbook should reference.
    organism_playbook_top_k: int = 5
    # Minimum task `eval_score` for a closure to be mineable as a skill.
    # Tied to verifiable outcomes — only sibling-evaluated wins count.
    organism_min_eval_score: float = 0.7
    # When True, `fill_open_vacancies` breeds + assigns a fresh genome to
    # every new hire. When False, new hires get the canonical genome
    # for their role (or, if no genome exists yet, no organism injection).
    organism_breed_on_hire: bool = True
    # Hard cap on the number of items in any single genome section
    # (principles/heuristics/antipatterns). Keeps prompts bounded as the
    # organism evolves across many generations.
    organism_section_cap: int = 12
    # ---- Adaptive mutation (anti-convergence) ----
    # When True, the breeder measures each role's genetic diversity and fitness
    # trend and adapts the mutation rate: raise it to explore when the gene pool
    # converges or fitness plateaus; lower it to exploit when diverse and
    # improving. `organism_mutation_prob` is the baseline it adapts around.
    organism_adaptive_mutation: bool = True
    # Clamp range for the adapted mutation probability.
    organism_mutation_prob_min: float = 0.2
    organism_mutation_prob_max: float = 0.95
    # Diversity (mean pairwise Jaccard distance, 0..1) the controller steers
    # toward — below it mutation rises, above it mutation falls.
    organism_diversity_target: float = 0.5
    # How hard the controller pushes per unit of diversity gap.
    organism_diversity_gain: float = 0.6
    # Extra mutation probability added when a role's fitness has plateaued.
    organism_stagnation_boost: float = 0.2

    @classmethod
    def load(cls, path: Path) -> "CompanyConfig":
        if not path.exists():
            return cls()
        return cls.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


# Written into every company the playground hosts for a visitor.
HOSTED_MARKER = "playground.json"


def is_hosted(root: Path) -> bool:
    """Is this company a playground visitor's, on someone else's machine? Then it
    may not use anything of the host's: programs, folders, or keys from the
    environment."""
    return (root / HOSTED_MARKER).exists()


def may_run_code(root: Path, cfg: "CompanyConfig | None" = None) -> bool:
    """May agents of the company in ``root`` start programs on this machine?

    The one place that decides it: for shell.exec, tests.run, verify_cmd and the
    account-based model providers. Closed on doubt. A hosted company never may,
    whatever its config says: the dashboard rewrites that file, and a reader
    that caught it half-written used to get the defaults, which allow it.
    """
    if is_hosted(root):
        return False
    if cfg is None:
        try:
            cfg = CompanyConfig.load(root / "config" / "company.yaml")
        except Exception:  # noqa: BLE001 - unreadable config
            return False
    return bool(cfg.shell_tools_enabled)


def write_company_yaml(path: Path, data: dict[str, Any]) -> None:
    """Replace the file in one step, so no reader ever sees half of it."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                   encoding="utf-8")
    os.replace(tmp, path)


def load_role_templates(roles_dir: Path) -> dict[str, RoleTemplate]:
    templates: dict[str, RoleTemplate] = {}
    if not roles_dir.exists():
        return templates
    for f in sorted(roles_dir.glob("*.yaml")):
        data: dict[str, Any] = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        rt = RoleTemplate.model_validate(data)
        templates[rt.role] = rt
    return templates

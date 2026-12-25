# AI Organism — Comprehensive Project Guide

> The single source of truth for **what AI Organism is, how it's structured, and where every concept lives**. If you're a new contributor about to touch the code, read this end-to-end first. For a Founder-facing walkthrough of using AI Organism, see `docs/USER_GUIDE.md`.

---

## Table of contents

1. [Vision & elevator pitch](#1-vision--elevator-pitch)
2. [Design pillars & invariants](#2-design-pillars--invariants)
3. [High-level architecture](#3-high-level-architecture)
4. [Repository layout](#4-repository-layout)
5. [Filesystem & per-company data layout](#5-filesystem--per-company-data-layout)
6. [Database schema](#6-database-schema)
7. [Migrations](#7-migrations)
8. [Concept: the Agent](#8-concept-the-agent)
9. [Per-turn execution (Runtime.run_turn)](#9-per-turn-execution-runtimerun_turn)
10. [LLM gateway & backends](#10-llm-gateway--backends)
11. [Memory: core + episodic](#11-memory-core--episodic)
12. [Message bus & inbox cursor](#12-message-bus--inbox-cursor)
13. [Tasks](#13-tasks)
14. [Reviews, KPIs & composite scoring](#14-reviews-kpis--composite-scoring)
15. [Promotion / demotion / fire / hire engine](#15-promotion--demotion--fire--hire-engine)
16. [Auditor (anti-collusion)](#16-auditor-anti-collusion)
17. [Scheduler](#17-scheduler)
18. [Crash recovery](#18-crash-recovery)
19. [Workspace sandbox](#19-workspace-sandbox)
20. [Domain packs](#20-domain-packs)
21. [Built-in tool reference](#21-built-in-tool-reference)
22. [CLI reference](#22-cli-reference)
23. [Web dashboard](#23-web-dashboard)
24. [Configuration: company.yaml + role yamls](#24-configuration-companyyaml--role-yamls)
25. [Audit log conventions](#25-audit-log-conventions)
26. [Testing](#26-testing)
27. [How to add things](#27-how-to-add-things)
28. [Operational runbook](#28-operational-runbook)
29. [Glossary](#29-glossary)

---

## 1. Vision & elevator pitch

**AI Organism** is a self-organizing AI company on a single API key. One human Founder issues directives. A hierarchy of AI agents — sharing one underlying model — runs the company: planning, building, reviewing each other, getting promoted, and getting fired.

The differentiator is **org-as-substrate**: roles, persistent memory, KPIs, and promotion pressure produce emergent specialization out of a uniform base model. The model isn't special; the *organization around it* is.

A deployment is **one directory**. `cwd/config/` defines the company; `cwd/data/` is its state. You can `tar` the directory, move it to a new machine, run `ai-organism run`, and it picks up exactly where it left off — every agent's memory, every task tree, every review history.

---

## 2. Design pillars & invariants

These are non-negotiable. Don't violate them; if you must, ask the Founder first.

| # | Pillar                          | Mechanism |
|---|---------------------------------|-----------|
| 1 | **Single LLM in-flight**        | `LLMGateway.complete` holds one `asyncio.Lock`. Optionally a cross-process `gateway_lock` row when `AI_ORGANISM_GATEWAY_LOCK=1`. |
| 2 | **Persistence is identity**     | Agent = `agents` row + `data/agents/<id>/`. Killing the process and restarting must always resume cleanly. |
| 3 | **No special models**           | Every agent uses the same gateway. Differentiation is role + memory + tools + authority — never branch on "model" per role. |
| 4 | **Promotion as gradient**       | KPIs → composite → promote/demote/fire engine. Bottom performers must be removable. |
| 5 | **Auditable**                   | Every message, tool call, review, hire/fire, crash, audit flag is in SQLite. |
| 6 | **Domain-agnostic**             | Founder configures product per deployment. No vertical hard-coded. Domain packs plug in role bundles. |
| 7 | **One directory ≡ one company** | `Paths(root=cwd)` is the only entry point. CLI never assumes anything outside `cwd`. |
| 8 | **No important state in memory**| Schedulers, registries, gateways are all reconstructible from SQLite alone. |

---

## 3. High-level architecture

```
                ┌────────────────────────────────────────────────┐
   Founder ───▶ │  CLI (typer)   /  Web dashboard (FastAPI+HTMX) │
                └─────────────┬──────────────────────────────────┘
                              │
                              ▼
                    ┌──────────────────────┐         single asyncio.Lock
                    │      Scheduler       │ ───┐    (+ optional cross-proc
                    │ (single-worker prio) │    │     gateway_lock row)
                    └──────┬───────────────┘    │
                           │ tick()             │
                           ▼                    ▼
                    ┌──────────────────────┐ ┌─────────────┐
                    │     Runtime.run_turn │ │ LLMGateway  │
                    │  (turn_runs crash    │◀┤ + backend   │
                    │   receipt)           │ └─────────────┘
                    └──┬─────────┬─────────┘
                       │         │
              ┌────────▼─┐   ┌───▼────────────────────────┐
              │ Memory   │   │ Tool registry + dispatch   │
              │ core+ep  │   │ memory.* message.* task.*  │
              └──────────┘   │ review.* fs.* shell.exec   │
                             │ + pack tools (software /   │
                             │   research / ops)          │
                             └─┬─────────┬────────────────┘
                               │         │
                ┌──────────────▼┐  ┌─────▼────────────┐  ┌──────────────┐
                │ Persistent    │  │ TaskRegistry     │  │ ReviewStore  │
                │ MessageBus    │  │ (parent/child    │  │ + KPICollector│
                │ + cursor      │  │  rollup)         │  │ + Scoring     │
                └──────┬────────┘  └─────┬────────────┘  └─────┬────────┘
                       │                 │                     │
                       └───────┬─────────┴────────┬────────────┘
                               ▼                  ▼
                          ┌──────────────────────────┐
                          │   central SQLite DB      │
                          │  data/ai_organism.sqlite       │
                          │  WAL · FK · user_version │
                          └─────────┬────────────────┘
                                    │
                                    ▼
                  ┌──────────────────────────────────┐
                  │ PromotionEngine + Auditor        │
                  │ (period-driven, idempotent,      │
                  │  archives memory dirs on fire)   │
                  └──────────────────────────────────┘
```

**Hot path of one turn**: `Scheduler.pick_next` → `Runtime.run_turn(agent)` → `begin_turn` (turn_runs receipt) → render system prompt → `LLMGateway.complete` → parse `<tool_call>` blocks → execute tools → optional second LLM round (multi-step loop, default 4) → write `turns` row → `finish_turn` → return.

---

## 4. Repository layout

```
AI Organism/
├── README.md            -- pitch + quickstart + status table
├── pyproject.toml       -- typer/pydantic/yaml/jinja/httpx/rich + dashboard extra
├── docs/
│   ├── GUIDE.md         -- (this file) full project map
│   └── USER_GUIDE.md    -- Founder-facing usage walkthrough
├── ai_organism/               -- Python package
│   ├── __init__.py
│   ├── cli.py           -- Typer CLI (every Founder-facing command)
│   ├── config.py        -- pydantic schemas: CompanyConfig, RoleTemplate, Authority
│   ├── bootstrap.py     -- DEFAULT_ROLES, DEFAULT_ORG, write_defaults, seed_default_org
│   ├── db.py            -- SCHEMA + _MIGRATIONS + init_db + connect
│   ├── util.py          -- now_iso, transaction, write_audit, read_audit_payload
│   ├── control.py       -- runtime_state KV (paused / shutdown_requested)
│   ├── storage/
│   │   └── paths.py     -- Paths dataclass: every file location lives here
│   ├── llm/
│   │   ├── gateway.py   -- LLMGateway (single-flight lock, optional xproc lock)
│   │   ├── openai_backend.py
│   │   └── copilot_backend.py
│   ├── memory/
│   │   ├── core.py      -- CoreMemory (markdown, soft+hard cap)
│   │   └── episodic.py  -- EpisodicMemory (per-agent SQLite + FTS5)
│   ├── bus/
│   │   └── messages.py  -- MessageBus (KINDS, send/inbox/cursor_for/advance_cursor)
│   ├── org/
│   │   ├── registry.py  -- AgentRecord, OrgRegistry (hire/fire/archive/vacancies/chart)
│   │   ├── promotion.py -- PromotionEngine (T_PROMOTE/T1/T2 thresholds)
│   │   └── audit.py     -- Auditor (peer-collusion scan)
│   ├── tasks/
│   │   └── registry.py  -- TaskRegistry (parent/child rollup)
│   ├── reviews/
│   │   ├── store.py     -- ReviewStore (rows in `reviews`)
│   │   ├── kpis.py      -- KPICollector (outcomes + reports_growth math)
│   │   ├── scoring.py   -- composite_score (weighted, renormalized)
│   │   └── period.py    -- ReviewPeriod (collect → finalize → request mgr reviews)
│   ├── agent/
│   │   ├── agent.py     -- Agent dataclass + .hydrate
│   │   ├── tools.py     -- ToolRegistry + parser (<tool_call>...)
│   │   ├── builtin_tools.py -- memory.* message.* founder.* task.* review.* fs.* shell.exec
│   │   ├── runtime.py   -- Runtime.run_turn (multi-step loop, prompt rendering)
│   │   ├── recovery.py  -- begin_turn / finish_turn / fail_turn / sweep_crashed_turns
│   │   └── sandbox.py   -- resolve_in_workspace + SandboxError
│   ├── scheduler/
│   │   └── worker.py    -- Scheduler (priority + token budget + sweep on init)
│   ├── packs/
│   │   ├── core.py      -- Pack dataclass + register_pack/get_pack/list_packs
│   │   ├── _common.py   -- pack_path / append_jsonl / read_jsonl helpers
│   │   ├── software.py  -- repo.* pr.* lint.* tests.* + qa_engineer/release_manager
│   │   ├── research.py  -- lit.* cite.* report.* + literature_scout/report_writer
│   │   └── ops.py       -- sop.* schedule.* comms.* + ops_lead/comms_specialist
│   └── web/
│       ├── app.py       -- FastAPI app (build_app + _LazyApp)
│       └── templates/   -- Jinja2 + HTMX (no node, no npm)
└── tests/
    ├── test_smoke.py                 -- bootstrap + restart-safety
    ├── test_hierarchy.py             -- cascade + fairness + restart-safety
    ├── test_default_org.py           -- 8-agent seed + task tree rollup
    ├── test_reviews_kpis.py          -- composite math, blinded peer review
    ├── test_promotion.py             -- promote/demote/fire/audit
    ├── test_founder_ux.py            -- CLI control + dashboard endpoints
    ├── test_packs.py                 -- pack install + per-pack tools
    ├── test_self_rewrite.py          -- self-rewriting role templates
    ├── test_evolution.py             -- KPI-driven org evolution
    ├── test_federation.py            -- cross-company federation
    ├── test_marketplace.py           -- memory-inheritance marketplace
    ├── test_organism.py              -- genome / playbook / skill cards
    ├── test_crash_recovery.py        -- turn_runs / sweep / sandbox / replay
    ├── test_hardening.py             -- core correctness + idempotency
    ├── test_reliability.py           -- gateway lock, circuit breaker, budgets
    ├── test_security_hardening.py    -- audit chain, injection defenses, shell gating
    ├── test_governance.py            -- RBAC, HITL, evidence, jobs, anchoring, HMAC
    ├── test_local_backend.py         -- local / ollama backend adapters
    └── test_web_asgi.py              -- ASGI shim regression
```

**Key entry points:**

- `ai-organism = "ai_organism.cli:app"` (in `pyproject.toml`) — every Founder command.
- `ai_organism.web.app:app` — the dashboard ASGI handle for `uvicorn`.
- `ai_organism.bootstrap.write_defaults` + `seed_default_org` — one-shot company creation.
- `ai_organism.scheduler.worker.Scheduler` — the single-worker runtime.

---

## 5. Filesystem & per-company data layout

`Paths(root=Path.cwd())` (in `ai_organism/storage/paths.py`) is the only definition of where things live. Every component derives its paths from this.

```
<cwd>/
├── config/
│   ├── company.yaml          -- CompanyConfig (mission, product_brief, period size, default_backend)
│   ├── prompts/
│   │   └── base.j2           -- reserved; the active prompt is rendered programmatically
│   └── roles/
│       ├── ceo.yaml ... intern.yaml      -- 13 default roles
│       └── (pack-installed roles)        -- qa_engineer.yaml, ops_lead.yaml, ...
└── data/
    ├── ai_organism.sqlite          -- THE central SQLite DB (WAL mode)
    ├── archive/              -- fired agents' memory dirs land here
    │   └── <agent_id>/
    └── agents/
        └── <agent_id>/
            ├── core_memory.md     -- markdown, soft cap 4000 / hard cap 8000 chars
            ├── episodic.sqlite    -- FTS5-indexed log of every observation
            └── workspace/         -- sandbox for fs.* / shell.exec / pack tools
                ├── ...arbitrary agent-owned files...
                ├── prs/, sops/, comms/, ...   -- pack outputs
                └── .ai_organism/                    -- pack metadata (commits.jsonl, test_runs.jsonl)
```

**Invariant**: anything an agent writes via tools lives under `data/agents/<id>/workspace/`. The workspace sandbox enforces this; the `core_memory.md` and `episodic.sqlite` are *outside* the workspace and only writable through the `memory.*` tools.

---

## 6. Database schema

Single SQLite file at `data/ai_organism.sqlite`, opened with WAL + FK + autocommit (explicit `transaction()` for multi-step writes — see `ai_organism.util.transaction`).

| Table              | Purpose                                                                                  |
|--------------------|------------------------------------------------------------------------------------------|
| `agents`           | Org chart. `id, name, role, rank, manager_id, status, hire_date, fire_date`.             |
| `messages`         | Persistent message bus. `recipient_id IS NULL` ⇒ the Founder.                            |
| `tasks`            | Parent/child task tree. `parent_id` self-FK with `ON DELETE CASCADE`.                    |
| `reviews`          | Manager + peer reviews. `reviewer_id IS NULL` for blinded peer rows.                     |
| `kpis`             | Per-period metric values. `metric ∈ {outcomes, reports_growth, manager_review, peer_review, composite, strike}`. |
| `audit_log`        | Append-only event stream. `detail` is JSON via `write_audit`.                            |
| `turns`            | One row per *successful* `run_turn`. Token counts, duration, summary.                    |
| `scheduler_state`  | Per-agent: `last_turn_ts, pinned, tokens_today, tokens_day, last_seen_message_id`.       |
| `vacancies`        | Open positions. `filled_by` and `filled_ts` both NULL ⇒ open.                            |
| `gateway_lock`     | Single-row cross-process advisory lock for the LLM gateway.                              |
| `runtime_state`    | KV table for `paused` / `shutdown_requested`.                                  |
| `turn_runs`        | Crash receipts. `status ∈ {running, done, failed, crashed}`. Orphan `running` ⇒ swept on next start. |

**Indexes** (selected): `agents(manager_id)`, `agents(status)`, `messages(recipient_id, ts)`, `tasks(owner_id, status)`, `reviews(reviewee_id, period)`, `kpis(agent_id, period)`, `audit_log(event, ts)`, `turns(agent_id, ts)`, `vacancies(filled_by, role)`, `turn_runs(status, started_ts)`.

**Per-agent episodic** (separate file, `data/agents/<id>/episodic.sqlite`): one `entries(id, ts, kind, title, body)` table + `entries_fts` FTS5 virtual table + insert/update/delete triggers.

---

## 7. Migrations

`ai_organism/db.py` ships:

- `SCHEMA` — full `CREATE TABLE IF NOT EXISTS …` script for fresh DBs.
- `_MIGRATIONS: list[Callable[[Connection], None]]` — append-only list. **Never edit a shipped migration; always append.**
- `SCHEMA_VERSION = len(_MIGRATIONS)` — tracked via `PRAGMA user_version`.
- `init_db(path)` — runs `SCHEMA` then any unapplied migrations, bumps `user_version`.

Current migrations:

| v | Function                       | What it does |
|---|--------------------------------|--------------|
| 1 | `_migrate_v1_inbox_cursor`     | Adds `scheduler_state.last_seen_message_id` (inbox cursor). |
| 2 | `_migrate_v2_runtime_state`    | Creates `runtime_state` table (runtime control). |
| 3 | `_migrate_v3_turn_runs`        | Creates `turn_runs` table + index (crash recovery). |

When adding a feature that needs schema:

1. Add the new `CREATE TABLE` to the `SCHEMA` constant (so fresh DBs ship correct).
2. Append a `_migrate_vN_…(conn)` function to `_MIGRATIONS` (so legacy DBs catch up).
3. Add a test (e.g. in `tests/test_hardening.py`) that verifies an "old" DB (manually devolved) gets migrated.

---

## 8. Concept: the Agent

An agent is **just a row in `agents` + a folder in `data/agents/<id>/`**. Nothing more.

`Agent.hydrate(paths, record, role_template)` (in `ai_organism/agent/agent.py`) loads/creates the folder and returns:

```python
@dataclass
class Agent:
    record: AgentRecord            # row from the agents table
    role: RoleTemplate             # parsed from config/roles/<role>.yaml
    core_memory: CoreMemory        # data/agents/<id>/core_memory.md
    episodic: EpisodicMemory       # data/agents/<id>/episodic.sqlite
    workspace: Path                # data/agents/<id>/   (note: NOT the sandbox sub-dir)
```

The workspace sandbox uses a *sub-directory* `workspace/` of the agent folder. Use `paths.workspace_dir(agent_id)` for that — it's resolved (canonicalized).

**Lifecycle**:

- **Hire** → `OrgRegistry.hire(name, role, rank, manager_id?)` — atomic INSERT into `agents` + `scheduler_state` + audit.
- **Seed** → `ai-organism seed` calls `bootstrap.seed_default_org(...)` to hire the 8 default agents in dependency order (manager-first).
- **Run** → `Scheduler.tick()` picks one agent, hydrates it, runs one turn.
- **Review** → at period boundary, `ReviewPeriod.collect_kpis()` + `.finalize()` → composite scores stored as `kpis(metric='composite')`.
- **Promote/Demote/Fire** → `PromotionEngine.apply(period)` reads composites, mutates org, opens vacancies.
- **Hire (regen)** → `PromotionEngine.fill_open_vacancies()` instantiates fresh agents into every open vacancy.

---

## 9. Per-turn execution (Runtime.run_turn)

`ai_organism/agent/runtime.py`. This is the single most important function — read it once carefully.

```
Runtime.run_turn(agent):
  run = begin_turn(db, agent_id)        # writes turn_runs row, status='running'
  try:
    period = derive from turns count
    since  = bus.cursor_for(agent_id)
    unread = bus.inbox(agent_id, since_id=since, limit=20)

    sys_prompt = render(DEFAULT_PROMPT,                # role/manager/reports/tools/core memory
                        + last_composite + rank_note,  # promotion pressure surfaced
                        + <manager_id>, <reports_ids>) # hidden markers for the test-suite backend

    user_msg   = "## Unread inbox\n..." + recent episodic entries

    for step in range(max_steps):       # default 4
        resp  = await gateway.complete(LLMRequest(system=sys_prompt, messages=...))
        prompt_tokens, output_tokens, duration_ms accumulated
        reply = parse_reply(resp.text)  # .calls, .problems, .prose, .notes
        if not reply.calls and not reply.problems:
            break                       # the model declined to act -> end turn
        for (name, args) in calls:
            if not allowed_by_role(name): record "permission denied"
            else: result = await tool.fn(ctx, args)
            tool_outputs.append(...)
        # calls that could not be read are added as failed results
        # feed tool outputs back as a user message for the next round
        # (up to tool_output_max_chars each, saying how much was left out)

    if unread: bus.advance_cursor(agent_id, max(m.id for m in unread))
    episodic.log("thought", prose, ...) for the turn's prose
    episodic.log("tool", ...) for each tool output
    INSERT into turns (...) → turn_id
    UPDATE scheduler_state (last_turn_ts, tokens_today, tokens_day)
    finish_turn(db, run, turn_id=turn_id)
    return {agent_id, prose, tool_outputs, tokens, duration_ms, steps, period}
  except BaseException as e:
    fail_turn(db, run, error=...)
    raise
```

**Why this shape**:

- **Multi-step loop** lets the model react to tool outputs without burning a whole scheduler tick. Default cap is 4 steps to keep token costs bounded.
- **Inbox cursor** means each turn only sees *new* messages; previous turns advanced the cursor.
- **Crash receipt** (turn_runs) is opened *before* the LLM call. If the process is killed mid-turn, no `turns` row is committed and the orphan `turn_runs` row gets swept on next start. The bookkeeping invariant is: **if it isn't in `turns`, it didn't happen**.

**Hidden markers** (`<manager_id>`, `<reports_ids>`): these go in the system prompt so the test suite's deterministic backend (`tests/mock_llm.py`) can decide whether to delegate down or report up. Real LLM backends ignore them.

---

## 10. LLM gateway & backends

`ai_organism/llm/gateway.py`:

```python
class LLMGateway:
    async def complete(req: LLMRequest) -> LLMResponse:
        async with self._lock:                  # one in-flight per process
            await self._acquire_xproc()         # opt-in cross-process lock
            ...
            resp = await self._backend.complete(req)
            ...
```

- `_lock: asyncio.Lock` — the **single-key invariant** in code. Every LLM call serializes here.
- `_acquire_xproc / _release_xproc` — when `AI_ORGANISM_GATEWAY_LOCK=1`, a single `gateway_lock` row is claimed via `BEGIN IMMEDIATE` for the duration of each call. Two processes sharing the same DB can't pile onto the API key.
- `min_interval_s` — optional rate limiter.

`build_gateway(name)` dispatches to a backend by env / arg:

| Backend  | File                          | Notes |
|----------|-------------------------------|-------|
| `local`  | `ai_organism/llm/local_backend.py`  | OpenAI-compatible local server (Ollama `/v1`, LM Studio, llama.cpp, vLLM, LocalAI, …). No API key required. Env: `AI_ORGANISM_LOCAL_BASE_URL`, `AI_ORGANISM_LOCAL_MODEL`, `AI_ORGANISM_LOCAL_API_KEY`, `AI_ORGANISM_LOCAL_TIMEOUT`. |
| `ollama` | `ai_organism/llm/local_backend.py`  | Native Ollama `/api/chat`. Env: `AI_ORGANISM_OLLAMA_BASE_URL` (or `OLLAMA_HOST`), `AI_ORGANISM_OLLAMA_MODEL`, `AI_ORGANISM_OLLAMA_KEEP_ALIVE`. |
| `openai` | `ai_organism/llm/openai_backend.py` | Hosted OpenAI-compatible REST. Honors `OPENAI_API_KEY`/`OPENAI_BASE_URL`/`OPENAI_MODEL`. Refuses to start without a key when targeting `api.openai.com`; for local servers prefer `local`. |
| `copilot`| `ai_organism/llm/copilot_backend.py`| Spawns the GitHub Copilot CLI as a subprocess (one call at a time). |

Backends are a `Protocol` with `name: str` and `async def complete(req) -> LLMResponse`. Adding one is straight-forward.

---

## 11. Memory: core + episodic

Two memory layers, by design:

**Core memory** (`ai_organism/memory/core.py`)
- One markdown file per agent: `data/agents/<id>/core_memory.md`.
- **Always loaded** into the system prompt verbatim.
- Soft cap 4000 chars (warning), hard cap 8000 chars (refuse append).
- Tools: `memory.core_read`, `memory.core_append`, `memory.core_compact`.
- "Compact when full" is itself a measurable skill — the act of summarizing one's own memory shows up in episodic logs.

**Episodic memory** (`ai_organism/memory/episodic.py`)
- One SQLite file per agent: `data/agents/<id>/episodic.sqlite`.
- Schema: `entries(id, ts, kind, title, body)` + `entries_fts` FTS5 virtual table + INSERT/DELETE/UPDATE triggers keeping them in sync.
- Every turn logs a `thought` row + one `tool` row per tool call.
- Tool: `memory.search query="..." n=5` — FTS over the agent's own log.

The **runtime renders the most-recent 5 episodic entries** into the user message of each turn so the model can see what it just did even before searching.

---

## 12. Message bus & inbox cursor

`ai_organism/bus/messages.py`. Persistent FIFO over the `messages` table.

```python
KINDS = {
    "directive", "question", "report", "review",
    "review.request", "review.peer", "review.manager",
    "vote", "system", "escalation",
}
```

Send: `bus.send(sender_id=..., recipient_id=...|None, kind, body, subject?, in_reply_to?)`. `recipient_id=None` ⇒ message goes to the Founder. Unknown `kind` raises `ValueError`.

**Inbox cursor**

`scheduler_state.last_seen_message_id` per agent. The Runtime calls:

```python
since  = bus.cursor_for(agent_id)
unread = bus.inbox(agent_id, since_id=since, limit=20)
...  # render into prompt
bus.advance_cursor(agent_id, max(m.id for m in unread))   # never goes backwards
```

So agents only see new messages each turn. The `message.inbox` tool also reads via the cursor, then advances.

---

## 13. Tasks

`ai_organism/tasks/registry.py`. Parent/child trees with rollup:

- States: `open | in_progress | done | abandoned` (terminal: `done`, `abandoned`).
- `create(parent_id=...)` bumps an `open` parent to `in_progress` and validates the parent exists.
- `assign(task, owner)` flips `open → in_progress` if needed.
- `close(task, status, rollup=True)` walks up the parent chain. Each parent whose children are all terminal closes too: `done` if **any** child was `done`, else `abandoned`.
- When an *agent* closes the last subtask, the parent does not close by itself: its owner is woken to check the whole and close it, so the parent's own checks run. Only a parent without an active owner rolls up.
- `reopen(task, reason)` puts a closed task, and parents it closed, back in progress.
- `tree(root_id)` renders an indented ASCII tree.

Tools: `task.create`, `task.assign`, `task.close`, `task.show`, `task.reopen`, `task.list`, `task.tree`.

Outcomes KPI is a deterministic function of which tasks each agent owned and closed in a period — see §14.

---

## 14. Reviews, KPIs & composite scoring

Three concepts that compose into the **promotion gradient**.

**KPIs** (`ai_organism/reviews/kpis.py`)

- `outcomes` — deterministic function of completed-vs-abandoned task priority:
  ```
  raw   = sum(priority for done tasks)
        - 0.5 * sum(priority for abandoned tasks)
  denom = max(5, 5 * num_terminal_tasks)
  outcomes = clamp01(raw / denom)
  ```
  Returns `None` when the agent owned no terminal tasks in the window — signal-less, not punished.
- `reports_growth` — managers only:
  ```
  score = clamp01(0.5 + 0.1 * (hires - fires) + 0.05 * active_count)
  ```
  Returns `None` for non-managers.

**Reviews** (`ai_organism/reviews/store.py` + tools)

- `review.manager`: caller must be `reviewee.manager_id`. Idempotent per `(reviewer, reviewee, period)`.
- `review.peer`: siblings only (same `manager_id`, not self). **Stored blinded** — `reviews.reviewer_id = NULL`. The actual reviewer is recorded only in `audit_log event='review.peer.blinded'` (JSON payload `{review_id, reviewee, period}`) for auditor accounting.

**Composite score** (`ai_organism/reviews/scoring.py`)

```
weights = { outcomes: 0.40, manager_review: 0.25, peer_review: 0.20, reports_growth: 0.15 }
present = {k: v for k, v in components.items() if v is not None}
weights_used = {k: weights[k] / sum(weights[k] for k in present)  for k in present}
composite = sum(weights_used[k] * v for k, v in present.items())
```

Missing components are **renormalized** so an intern with no reports isn't penalized for not being a manager.

**Period orchestration** (`ai_organism/reviews/period.py`)

```python
rp = ReviewPeriod(paths, registry, period="P0001")
rp.collect_kpis()                   # writes outcomes / reports_growth into kpis
rp.request_manager_reviews(bus)     # nudge each manager via review.request msgs
rp.finalize()                       # computes + stores composites; audit_log entry
```

Periods are auto-derived: the Runtime computes `P{1 + (turn_count // review_period_turns):04d}` unless `runtime.current_period` is set explicitly. The previous period's composite + the agent's rank-among-active-agents are surfaced **in the system prompt itself**, so the model sees its own promotion pressure.

CLI: `ai-organism review-period run --period P0001 [--request-managers]`.

---

## 15. Promotion / demotion / fire / hire engine

`ai_organism/org/promotion.py`. Thresholds:

```
T_PROMOTE = 0.75
T1_DEMOTE = 0.30
T2_FIRE   = 0.20
```

For each active agent's `kpis(metric='composite', period=P)`:

| Composite range          | Action                                                                 |
|--------------------------|------------------------------------------------------------------------|
| `>= 0.75`                | Promote (if higher-rank vacancy exists). Opens backfill vacancy at old role. |
| `>= 0.30 and < 0.75`     | No action.                                                             |
| `>= 0.20 and < 0.30`     | Demote one rank using `DEFAULT_DEMOTION_MAP`. If no lower role, fire.  |
| `< 0.20`                 | Strike. If the **previous period** also had a strike, fire-with-cause. |

**On fire**:

1. `OrgRegistry.reassign_reports(fired_id, fired.manager_id)` — reports move up.
2. `OrgRegistry.archive(paths, fired_id)` — flips status, then `shutil.move` of `data/agents/<id>/` → `data/archive/<id>/`. (Windows footnote: `EpisodicMemory` uses explicit `c.close()` instead of `with sqlite3.connect(...):` because the latter doesn't release WAL/SHM handles in time.)
3. `OrgRegistry.open_vacancy(role, rank, manager_id, reason)` — opens a vacancy row.

**On promote**: opens a backfill vacancy at the agent's *old* role+manager, then `set_role` + `set_manager` + `fill_vacancy`.

**Idempotence**: every applied action is logged as `audit_log event='promotion.applied'` with `payload={period, agent_id, kind}`. Re-running `apply(period)` skips already-applied (period, agent_id, kind) tuples.

**Order within `apply()`**: fire → demote → promote (so promotions can claim freshly-opened vacancies).

**Org regeneration**: `PromotionEngine.fill_open_vacancies()` walks every still-open vacancy, hires a fresh agent (`Hire-{role}-{n}`, slug-deduped), hydrates its memory dir, and fills the vacancy. CLI: `ai-organism promotion run --period P0001 --fill`.

---

## 16. Auditor (anti-collusion)

`ai_organism/org/audit.py`. Reads `audit_log` rows with `event='review.peer.blinded'` (the private mapping written by the peer-review tool), joins them to the corresponding `reviews` row, and counts per (reviewer, reviewee) pair across all periods.

Defaults:
- `count_threshold = 3` (min reviews before flagging)
- `high_threshold = 0.85` (sycophancy)
- `low_threshold = 0.15` (sabotage)

Each flag is persisted as `audit_log event='audit.flag.collusion'` with `payload={reviewer_id, reviewee_id, count, avg_score, direction}` and returned to the caller. CLI: `ai-organism audit run`.

---

## 17. Scheduler

`ai_organism/scheduler/worker.py`. Single-worker, priority-based. **The org table IS the queue** — no separate work queue persists.

Score for each active agent:

```
priority = w1 * urgency           # = unread message count
         + w2 * (1 / max(1, rank))
         + w3 * staleness         # seconds since last_turn_ts, capped at 1h
         + w4 * pinned            # founder-pinned bonus

defaults: w1=1.0, w2=0.5, w3=0.8, w4=5.0
```

Filter: agents over their per-day token budget (`role.authority.budget_tokens_per_day`) for the current UTC day are skipped.

Lifecycle hooks:

- `__init__` calls `sweep_crashed_turns(db_path)` — orphan `running` turn_runs become `crashed` + audit log entry. Result is exposed as `scheduler.swept_on_init: list[int]`.
- `tick()` returns `None` if `is_paused()`, otherwise picks the highest-scoring eligible agent and runs one turn.
- `run(max_turns)` ticks until `is_shutdown_requested()` or no eligible agents remain.

---

## 18. Crash recovery

`ai_organism/agent/recovery.py` + the `turn_runs` table.

```
turn_runs columns:
  id, agent_id, started_ts, finished_ts,
  status ∈ {running, done, failed, crashed},
  turn_id (FK→turns when status=done), error, pid
```

| Function                            | Effect |
|-------------------------------------|--------|
| `begin_turn(db, agent_id) -> TurnRun` | INSERT row with `status='running'`, current pid. |
| `finish_turn(db, run, turn_id)`     | `status='done'` + finished_ts + turn_id. |
| `fail_turn(db, run, error)`         | `status='failed'` + error text. |
| `sweep_crashed_turns(db)`           | All `running` rows → `crashed`, finished_ts=now, error="swept on restart"; one audit row per turn. Returns swept ids. |

Bookkeeping invariant: **the `turns` row and the `finish_turn` update are committed by the same try-block** as the LLM call. If anything fails between `begin_turn` and `finish_turn`, no `turns` row exists → no token/budget mutation → orphan turn_runs row is the receipt → next `Scheduler.__init__` sweeps it.

**`ai-organism replay --from-turn N`** reads `turns` (from id ≥ N) interleaved with `audit_log` entries newer than that turn's timestamp, JSON-aware, sorted, rendered as a Rich table. It re-derives state without re-running anything.

---

## 19. Workspace sandbox

`ai_organism/agent/sandbox.py`. Every filesystem-touching tool routes through:

```python
resolve_in_workspace(workspace: Path, rel: str) -> Path
```

- Rejects absolute paths.
- Rejects `..` traversal.
- Rejects symlinks whose deepest existing ancestor is outside the workspace.
- Returns a normalized `Path` even for non-existent leaf files (so `fs.write` can create parents).

`Paths.workspace_dir(agent_id)` returns the **resolved** (canonicalized) `data/agents/<id>/workspace/`, creating it if needed.

Tools that use it:
- Built-in: `fs.read`, `fs.write`, `fs.append`, `fs.edit`, `fs.list`, `shell.exec`.
- Pack tools: every `repo.*`, `pr.*`, `lint.*`, `tests.*`, `lit.*`, `cite.*`, `report.*`, `sop.*`, `schedule.*`, `comms.*` (via `ai_organism.packs._common.pack_path`).

`shell.exec` specifics:
- `cwd` forced to the workspace.
- `env` whitelisted to `{PATH, HOME, TEMP, TMP, AI_ORGANISM_WORKSPACE}` — parent secrets don't leak.
- Default timeout 15 s; hard cap 120 s.
- Programs in `shell_auto_approve` run at once; others wait for the Founder
  (`ai_organism/agent/shell_policy.py`). `python` and `pytest` always mean the
  interpreter running the company.
- Runs that exit cleanly are noted in `data/agents/<id>/runs.jsonl`, outside the
  workspace. `task.close` needs one that is newer than the delivered code
  (`ai_organism/tasks/proof.py`).
- stdout/stderr each truncated at 1 MB.

---

## 20. Domain packs

`ai_organism/packs/`. A `Pack` bundles role yamls + tools + (future) outcome evaluator.

```python
@dataclass
class Pack:
    name: str
    description: str
    roles: dict[str, str]                       # role_name -> yaml text
    tools: list[Tool]
    org_additions: list[(role, name, manager)]  # reserved for future org additions

    def install(self, roles_dir, *, force=False) -> list[str]:
        ... # writes role_name.yaml files; idempotent unless force=True
    def register(self, registry: ToolRegistry) -> None: ...
```

Each built-in pack module **self-registers** on import via `register_pack(name, factory)`. Importing `ai_organism.packs` triggers all three. `register_builtin_tools` calls `register_all_pack_tools(registry)` after the built-ins, so the tool registry is always complete; access is governed by role yaml `tools:` globs (same model as built-ins).

Built-in packs:

| Pack       | Roles                                  | Tools                                                          |
|------------|----------------------------------------|----------------------------------------------------------------|
| `software` | `qa_engineer`, `release_manager`       | `repo.snapshot`, `repo.commit`, `pr.draft`, `lint.check`, `tests.run` |
| `research` | `literature_scout`, `report_writer`    | `lit.search`, `cite.add`, `report.outline`                     |
| `ops`      | `ops_lead`, `comms_specialist`         | `sop.create`, `sop.list`, `schedule.set`, `schedule.list`, `comms.template` |

**All pack tools inherit the workspace sandbox** via `ai_organism.packs._common.pack_path`. A test in `tests/test_packs.py` verifies this with a `lint.check path="../../etc/hosts"` rejection.

`tests.run` and `lit.search` do the real thing. The rest write plain files into the workspace (`repo.commit` and `pr.draft` only take notes until a habitat repository is connected).

CLI: `ai-organism pack list | show <name> | install <name> [--force]`.

---

## 21. Built-in tool reference

Tool-call format (`ai_organism/agent/tools.py`). Several calls per reply are allowed and run in order; values are literal, so code needs no escaping:

```
<tool_call name="fs.write">
<arg name="path">hello.py</arg>
<arg name="text">
print("hello")
</arg>
</tool_call>
```

`<tool_call>name.path arg="value"</tool_call>` and a JSON body are also understood. A call that cannot be read exactly is returned to the agent as a failed result; it is never guessed at or dropped.

Tools take `(ctx: ToolContext, args: dict[str, str]) -> ToolResult(ok, output)`.

`ToolContext` fields (set in `Runtime.run_turn`):
- `agent_id: str`
- `core_memory: CoreMemory`
- `episodic: EpisodicMemory`
- `bus: MessageBus`
- `tasks: TaskRegistry`
- `reviews: ReviewStore`
- `registry: OrgRegistry`
- `current_period: str`
- `paths: Paths`

| Tool                    | Args                                                       | Effect |
|-------------------------|------------------------------------------------------------|--------|
| `memory.core_read`      | —                                                          | Returns `core_memory.md`. |
| `memory.core_append`    | `text`                                                     | Append a line; warn at soft cap; refuse over hard cap. |
| `memory.core_compact`   | `text`                                                     | Replace core memory wholesale. |
| `memory.search`         | `query`, `n=5`                                             | FTS over episodic log. |
| `message.send`          | `to`(agent_id|`founder`), `kind=report`, `subject`, `body` | Persist a message. |
| `message.inbox`         | `n=10`                                                     | Read unread (cursor-aware). |
| `founder.escalate`      | `body`                                                     | Send `kind='escalation'` to Founder. |
| `task.create`           | `title`, `description?`, `parent?`, `owner=self?`, `priority=5` | Create task; bump open parent to in_progress. |
| `task.assign`           | `id`, `to`                                                 | Reassign owner. |
| `task.close`            | `id`, `status=done|abandoned`, `evidence?`, `artifacts?`   | Close, freeze the listed files as deliverables, tell whoever created the task. Refused when the code was not run since its last change, or files were left out (`artifacts=none` to insist). When the last subtask closes, the parent's owner is woken to finish the parent. |
| `task.show`             | `id`, `file?`, `start?`, `lines?`                          | The request, evidence and delivered files, small ones in full; or one file. |
| `task.reopen`           | `id`, `reason`                                             | Send finished work back (creator or a manager above the owner; 3 times at most). |
| `task.list`             | `owner=self|<id>?`, `parent?`, `status?`, `n=20`           | List tasks. |
| `task.tree`             | `id`                                                       | Render an indented tree. |
| `review.manager`        | `to`, `period`, `score`, `rubric?`, `notes?`               | Manager → direct report. Idempotent. |
| `review.peer`           | `to`, `period`, `score`, `rubric?`, `notes?`               | Blinded peer review (siblings only). |
| `fs.read`               | `path`, `start?`, `lines?`                                 | utf-8 read, 1 MB cap, sandbox. Long files come in pages. |
| `fs.write`              | `path`, `text`                                             | Creates parents, sandbox. |
| `fs.append`             | `path`, `text`                                             | Add to the end, for files longer than one reply. |
| `fs.edit`               | `path`, `old`, `new`                                       | Replace one exact passage; refused unless it matches once. |
| `fs.list`               | `path?`                                                    | Directory listing in workspace. |
| `shell.exec`            | `cmd`, `timeout=15`                                        | Run one program with `cwd=workspace`, whitelisted env. |
| `repo.snapshot` (sw)    | `path?`                                                    | Recursive file listing. |
| `repo.commit` (sw)      | `msg`, `files=a.py,b.py`                                   | Append to `.ai_organism/commits.jsonl`. |
| `pr.draft` (sw)         | `title`, `body`                                            | Numbered `prs/NNNN.md` + `prs/_index.json`. |
| `lint.check` (sw)       | `path`                                                     | Long-line + TODO/FIXME flagger. |
| `tests.run` (sw)        | `path?`                                                    | Run the tests with pytest (or unittest). Fails when there are none. |
| `lit.search` (research) | `query`                                                    | Published works from Crossref, with DOI links. |
| `cite.add` (research)   | `key`, `title`, `authors=A;B`, `year`, `venue?`           | Append BibTeX with duplicate guard. |
| `report.outline` (res.) | `title`, `sections=A;B;C`, `path=report.md?`               | Markdown skeleton. |
| `sop.create` (ops)      | `id`, `title`, `steps=a;b;c`                               | Numbered steps to `sops/<id>.md`; refuses overwrite. |
| `sop.list` (ops)        | —                                                          | List SOP slugs. |
| `schedule.set` (ops)    | `when`(ISO ts), `what`                                     | Append to `schedule.jsonl`. |
| `schedule.list` (ops)   | —                                                          | Sorted ascending by `when`. |
| `comms.template` (ops)  | `kind=announcement|incident|weekly|directive_ack`, `audience` | Template into `comms/<kind>.md`. |

**Authority gating**: each role yaml has a `tools: ["memory.*", "fs.*", ...]` list. `ToolRegistry.is_allowed(name, globs)` is checked before dispatch in `Runtime.run_turn`.

---

## 22. CLI reference

Command groups are Typer sub-apps registered in `ai_organism/cli.py`.

**Top-level:**

| Command                                   | What |
|-------------------------------------------|------|
| `ai-organism init`                              | Create `config/` + `data/` + DB. |
| `ai-organism seed`                              | Hire the 8-agent default org. |
| `ai-organism hire <role> --name X [--manager]`  | Hire one agent. |
| `ai-organism fire <agent_id> [--reason]`        | Mark fired (no archive; use promotion engine for full eviction). |
| `ai-organism directive "..." [--to id]`         | Send a directive (default recipient: top-rank agent). |
| `ai-organism run --turns N`                     | Run scheduler for N turns. |
| `ai-organism org`                               | Print org chart. |
| `ai-organism tail [--n]`                        | Last N messages. |
| `ai-organism status`                            | paused/shutdown flags + counts. |
| `ai-organism pause | resume | shutdown`         | Runtime control flags. |
| `ai-organism tasks [--owner --status --tree id]`| List/render tasks. |
| `ai-organism replay --from-turn N [--n]`        | Replay turns + audit interleaved. |
| `ai-organism web [--host --port --reload]`      | Launch FastAPI dashboard. |

**Per-agent:**

| `ai-organism agent show <id>`     | Record + reports. |
| `ai-organism agent memory <id>`   | Print `core_memory.md`. |
| `ai-organism agent logs <id> --n` | Print last N episodic entries. |

**Reviews / promotion / audit:**

| `ai-organism review-period run --period P0001 [--request-managers]` | Collect + finalize composites. |
| `ai-organism promotion run --period P0001 [--fill]`                 | Apply T_PROMOTE/T1/T2; optional regen. |
| `ai-organism audit run`                                             | Peer-collusion scan. |

**Domain packs:**

| `ai-organism pack list`                       | All registered packs. |
| `ai-organism pack show <name>`                | Role yamls + tools. |
| `ai-organism pack install <name> [--force]`   | Copy role yamls into `config/roles/`. |

---

## 23. Web dashboard

`ai_organism/web/app.py`. FastAPI + Jinja2 + a single CDN HTMX `<script>`. **No node, no npm.**

`build_app(paths) -> FastAPI` is the testable factory. The module-level `app` is a `_LazyApp` ASGI shim that resolves `AI_ORGANISM_ROOT` (or cwd) on first request, so `uvicorn ai_organism.web.app:app` works unchanged.

**Routes:**

| Path                | Verb | What |
|---------------------|------|------|
| `/`                 | GET  | Index: counters, controls, live-tail of recent turns. |
| `/turns.partial`    | GET  | HTMX poll target (every 5 s on the index). |
| `/org`              | GET  | Org chart + open vacancies. |
| `/agent/{id}`       | GET  | Per-agent: turns, KPIs, unread, core memory, last 10 episodic, reports. |
| `/messages`         | GET  | Filtered message browser (`kind`, `agent`, `n`). |
| `/escalations`      | GET  | `kind='escalation'` to Founder. |
| `/audit`            | GET  | Audit log (JSON-aware). |
| `/control/pause`    | POST | Set paused flag → 303 → `/`. |
| `/control/resume`   | POST | Clear paused flag. |
| `/control/shutdown` | POST | Set shutdown_requested. |
| `/control/directive`| POST | Body=`body`/`to`. Sends directive via `MessageBus`. |

All data comes from SQLite on each request; the app holds no mutable state of its own.

---

## 24. Configuration: company.yaml + role yamls

**`config/company.yaml`** (`CompanyConfig` in `ai_organism/config.py`):

```yaml
name: "AI Organism Co."
mission: "..."
product_brief: |
  ...
review_period_turns: 50          # how many turns make one period
default_backend: ""              # optional fallback; providers are normally saved via the dashboard
data_dir: "data"
```

**`config/roles/<role>.yaml`** (`RoleTemplate`):

```yaml
role: senior_engineer
rank: 4                           # 1=founder, 2=ceo/auditor, 3=cxo/em, 4=lead, 5=ic, 6=intern
system_prompt_template: prompts/base.j2
description: "..."                # optional, surfaced in pack list
authority:
  can_assign_to: ["engineer", "intern"]
  can_review:    ["engineer", "intern"]
  can_propose_promotion: false
  can_hire: false
  can_fire: false
  budget_tokens_per_day: 200000
tools:
  - "memory.*"
  - "message.*"
  - "task.*"
  - "review.*"
  - "fs.*"
  - "shell.exec"
kpis: [outcomes, peer_review, manager_review]
```

`tools:` is a **glob list**, matched per-call by `fnmatch` in `ToolRegistry.is_allowed`. Pack-installed yamls extend this — every `qa_engineer` already gets `repo.*`, `pr.*`, `lint.*`, `tests.*`.

---

## 25. Audit log conventions

Every important event lives in `audit_log`. Use `ai_organism.util.write_audit(conn, event, actor_id, payload=...)` and `read_audit_payload(detail)` — never `INSERT INTO audit_log` directly.

- `payload` is JSON-serialized (`sort_keys=True`, `default=str`) into `detail`.
- Legacy plain-string `detail` values are still readable; `read_audit_payload` returns `dict|str|None`.

**Standard events** (alphabetical):

| Event                       | Actor       | Payload contains |
|-----------------------------|-------------|------------------|
| `archive`                   | (system)    | `agent_id`, `dst`(or `skipped`) |
| `audit.flag.collusion`      | reviewer_id | `reviewer_id`, `reviewee_id`, `count`, `avg_score`, `direction` |
| `fire`                      | (system)    | `agent_id`, `reason`, `cancelled_vacancies` |
| `hire`                      | (system)    | `agent_id`, `role`, `rank`, `manager_id`, `name` |
| `promotion.applied`         | (system)    | `period`, `agent_id`, `kind`, `detail`, `score`, `vacancy_id` |
| `promotion.apply`           | (system)    | `period`, `actions` (count) |
| `reassign`                  | (system)    | `from`, `to`, `count` |
| `reclass` / `rerank`        | (system)    | `agent_id`, `role`/`rank` |
| `review.peer.blinded`       | reviewer_id | `review_id`, `reviewee`, `period` |
| `review.period.finalize`    | (system)    | (legacy plain) `"<period>: <n> agents scored"` |
| `strike`                    | (system)    | `agent_id`, `period` |
| `turn.crashed`              | agent_id    | `turn_run_id`, `started_ts`, `pid` |
| `vacancy.open` / `.fill`    | (system)    | `vacancy_id`, `role`, `rank`, `manager_id`, `reason` / `agent_id` |

When adding a new event: pick a dot-separated lowercase name, write a JSON payload, and document it here.

---

## 26. Testing

```powershell
python -m pytest -q                        # full suite (~1 min)
python -m pytest tests/test_crash_recovery.py -v   # a single file
```

- All tests use a **deterministic offline backend** (`tests/mock_llm.py`), registered as provider id `mock` by `tests/conftest.py` through the public hooks `register_provider()` / `register_backend_kind()` — no API keys, fully offline, and never visible in the product.
- `pytest_asyncio` runs with `asyncio_mode = "auto"`.
- Each test file targets one feature area (e.g. `tests/test_promotion.py`). Convention: a fresh `Paths(root=tmp_path)` fixture per test.
- The crash-recovery tests verify recovery by *not* finishing a `begin_turn` and asserting `sweep_crashed_turns` reclassifies it.
- The pack tests verify pack tools inherit the workspace sandbox (e.g. `lint.check path="../../etc/hosts"` is rejected).

The full suite passes on a fresh checkout.

---

## 27. How to add things

### A new tool

1. Implement `async def _my_tool(ctx, args) -> ToolResult` in `ai_organism/agent/builtin_tools.py` (or a pack module).
2. Register in `register_builtin_tools(registry)` — give it a discoverable name (`category.action`) and a one-line description (it shows up in agent prompts).
3. If it touches the filesystem: route through `resolve_in_workspace` (or `pack_path`).
4. Add a test asserting it works **and** that `is_allowed("my.tool", ["my.*"])` gates it.
5. Update §21 of this guide.

### A new role

1. Add yaml to `ai_organism.bootstrap.DEFAULT_ROLES` (or to a pack's `_ROLES`).
2. If it should ship in the seed: add to `DEFAULT_ORG`. Otherwise hire on demand.
3. Add a demotion target to `DEFAULT_DEMOTION_MAP` if applicable.

### A new schema column / table

1. Add to `SCHEMA` so fresh DBs are correct.
2. Append a migration to `_MIGRATIONS` in `ai_organism/db.py` so legacy DBs catch up (idempotent — `IF NOT EXISTS` etc.).
3. Add a test that manually devolves a current DB and verifies `init_db` migrates it.
4. Bump the version note in §6 of this guide.

### A new audit event

Use `write_audit(conn, event="my.event", actor_id=..., payload={...})`. Document in §25.

### A new pack

1. Create `ai_organism/packs/<name>.py` with `_ROLES`, tool functions, and a `build() -> Pack` that calls `register_pack("<name>", build)` at module bottom.
2. Import it from `ai_organism/packs/__init__.py` (or rely on the existing pattern).
3. Pack tools must use `ai_organism.packs._common.pack_path` so they inherit the sandbox.
4. Add tests in `tests/test_packs.py` (or a new `test_pack_<name>.py`).

### A new LLM backend

1. Implement the `LLMBackend` Protocol (`name: str`, `async complete(req)`).
2. Either add a `Provider` entry in `ai_organism.llm.providers` (one line for
   OpenAI-compatible hosts) or register a custom kind with
   `register_backend_kind()`.
3. Tests stay deterministic on the suite's own registered backend (`tests/mock_llm.py`).

---

## 28. Operational runbook

**Start a company from scratch**:
```powershell
python -m pip install -e .[dev,dashboard]
$env:AI_ORGANISM_BACKEND = "gemini"   # or configure via the dashboard (/welcome)
$env:GEMINI_API_KEY = "AIza..."       # free key: https://aistudio.google.com/app/apikey
ai-organism init
ai-organism seed                      # 8 default agents
ai-organism directive "Plan a Chrome extension that summarizes PDFs."
ai-organism run --turns 50
ai-organism web                       # http://127.0.0.1:8765
```

**Install a domain pack**:
```powershell
ai-organism pack install software
ai-organism hire qa_engineer --name Quincy --manager <em-id>
```

**Run a review period**:
```powershell
ai-organism review-period run --period P0001 --request-managers
ai-organism promotion run --period P0001 --fill
ai-organism audit run
```

**Pause / shutdown**:
- Dashboard: click the buttons (POST `/control/pause` etc.).
- CLI: `ai-organism pause`, `ai-organism resume`, `ai-organism shutdown`.
- The scheduler honors flags on every tick — no kill needed.

**Recover from a crash**:
- Just run `ai-organism run --turns N` again. `Scheduler.__init__` calls `sweep_crashed_turns`. Check `ai-organism status` and the dashboard's `/audit` page (`turn.crashed` events) for the post-mortem. Replay with `ai-organism replay --from-turn <id>`.

**Debug a single agent**:
```powershell
ai-organism agent show ada
ai-organism agent memory ada
ai-organism agent logs ada --n 50
ai-organism tasks --owner ada
```

**Cross-process API safety**: set `AI_ORGANISM_GATEWAY_LOCK=1` in every shell that runs `ai-organism run`. The DB-backed advisory lock ensures only one process talks to the LLM at a time.

---

## 29. Glossary

| Term                | Meaning |
|---------------------|---------|
| **Founder**         | The single human user. Not an agent row. Receives messages with `recipient_id=NULL`. |
| **Agent**           | `agents` row + `data/agents/<id>/` directory + a `RoleTemplate`. |
| **Role**            | `config/roles/<role>.yaml` — authority + tool globs + KPIs declared. |
| **Rank**            | Integer 1 (Founder) … 6 (Intern). Lower = higher in org. |
| **Period**          | Window of `review_period_turns` turns. Label `P{n:04d}`. KPI/composite/promotion granularity. |
| **Composite**       | Weighted score (0–1) combining outcomes, manager review, peer review, reports growth. Drives promote/demote/fire. |
| **Vacancy**         | An open slot at `(role, rank, manager_id)`. `fill_open_vacancies` regenerates the org by filling them. |
| **Strike**          | A `kpis(metric='strike', value=1.0)` row. Two consecutive strikes ⇒ fire. |
| **Cursor**          | `scheduler_state.last_seen_message_id`. Per-agent inbox high-water mark. |
| **Workspace**       | `data/agents/<id>/workspace/` — the *only* place tools may write. Sandbox-checked. |
| **Pack**            | A pluggable bundle of role yamls + tools. Installed via `ai-organism pack install <name>`. |
| **Turn run**        | Crash receipt in `turn_runs`. `running` until the `turns` row is committed. |
| **Backend**         | An object implementing `LLMBackend.complete`. Anthropic / OpenAI-compatible / Ollama / Copilot are built-in. |
| **Single-flight**   | The `LLMGateway._lock` invariant: at most one `complete()` call in flight per process (and optionally per DB). |

---

*This guide tracks the current architecture: the full agent lifecycle, the LLM gateway, governance and trust controls (RBAC, HITL, verifiable outcomes, tamper-evident audit log), cross-company federation, and the deploy paved path.*

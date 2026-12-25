# AI Organism — User Guide

> **Audience:** the human Founder. You want to *use* AI Organism — set it up, point it at a goal, watch a hierarchy of AI agents work on it, and intervene when needed. For internal architecture see [`GUIDE.md`](GUIDE.md).

This guide is task-oriented and walks the full lifecycle: **install → bootstrap → direct → run → monitor → review/promote → evolve → operate**.

---

## 1. What AI Organism gives you

One terminal command (`ai-organism`) drives a self-organizing AI company:

- **One human (you), one API key.** Every agent shares the same LLM gateway.
- **A hierarchy of agents** — CEO, CTO, EM, engineers, interns, etc. — each with its own role, tools, memory, and KPIs.
- **One directory per company.** `cwd/config/` defines it; `cwd/data/` is its state. `tar` it, move it, resume it.
- **Auditable, resumable, sandboxed.** Every message, tool call, review, hire/fire is in `data/ai_organism.sqlite`. Crash the process, restart, it picks up.
- **Founder controls.** `pause`, `resume`, `shutdown`, `evaluate`, `approve`/`deny` risky tool calls, `replay` history, all from CLI or the web dashboard.

You don't write agents. You write a **company brief** and **role definitions**, then send directives.

---

## 2. Install

Requirements: **Python ≥ 3.11**.

```powershell
# from the AI Organism repo root
python -m pip install -e .[dev,dashboard]
```

- `dev` adds `pytest` / `pytest-asyncio`.
- `dashboard` adds `fastapi` + `uvicorn` for the web UI. Skip it if you only want CLI.

Verify:

```powershell
ai-organism --help
```

---

## 3. Pick an LLM backend

AI Organism picks a backend from the dashboard's saved Settings, then `$env:AI_ORGANISM_BACKEND`, then `default_backend` in `company.yaml`. With none of the three set, the dashboard's guided setup (`/welcome`) walks you through connecting a provider. In-tree backends:

| Backend   | When to use                                                                  | Required env vars |
|-----------|------------------------------------------------------------------------------|-------------------|
| `gemini`  | **Free-tier start** — key from [Google AI Studio](https://aistudio.google.com/app/apikey). | `GEMINI_API_KEY` |
| `local`   | **Any OpenAI-compatible local server** (Ollama `/v1`, LM Studio, llama.cpp, vLLM, LocalAI, text-generation-webui, KoboldCpp, …). No API key required. | optional: `AI_ORGANISM_LOCAL_BASE_URL`, `AI_ORGANISM_LOCAL_MODEL`, `AI_ORGANISM_LOCAL_API_KEY`, `AI_ORGANISM_LOCAL_TIMEOUT` |
| `ollama`  | Native Ollama `/api/chat` endpoint (slightly nicer errors, `keep_alive`).   | optional: `AI_ORGANISM_OLLAMA_BASE_URL` (or `OLLAMA_HOST`), `AI_ORGANISM_OLLAMA_MODEL`, `AI_ORGANISM_OLLAMA_KEEP_ALIVE` |
| `openai`  | Real OpenAI / Azure / OpenRouter / any hosted OpenAI-compatible API.         | `OPENAI_API_KEY`; optional `OPENAI_BASE_URL`, `OPENAI_MODEL` |
| `claude-cli` | Your Claude plan, through the `claude` command you signed in to. See [Getting started](../GETTING_STARTED.md#use-your-claude-or-chatgpt-account). | optional: `AI_ORGANISM_CLAUDE_MODEL` |
| `codex-cli`  | Your ChatGPT plan, through the `codex` command you signed in to.          | optional: `AI_ORGANISM_CODEX_MODEL` |
| `copilot` | GitHub Copilot LLM endpoint.                                                 | per `ai_organism/llm/copilot_backend.py` |

### Example — OpenAI (hosted)

```powershell
$env:AI_ORGANISM_BACKEND   = "openai"
$env:OPENAI_API_KEY  = "sk-..."
$env:OPENAI_BASE_URL = "https://api.openai.com/v1"   # optional
$env:OPENAI_MODEL    = "gpt-4o-mini"                 # optional
```

### Example — Local model via Ollama (recommended path for local)

```powershell
# 1. Install + start Ollama (https://ollama.com), then pull a model
ollama pull llama3.2          # or qwen2.5:3b, mistral, deepseek-r1:8b, etc.
ollama serve                  # in its own terminal

# 2. Point AI Organism at it. Ollama exposes BOTH endpoints; pick one.

# Option A — OpenAI-compatible shim (works for ~every local server)
$env:AI_ORGANISM_BACKEND = "local"
$env:AI_ORGANISM_LOCAL_BASE_URL = "http://127.0.0.1:11434/v1"
$env:AI_ORGANISM_LOCAL_MODEL    = "llama3.2"

# Option B — Ollama-native API
$env:AI_ORGANISM_BACKEND = "ollama"
$env:AI_ORGANISM_OLLAMA_MODEL = "llama3.2"
```

### Example — Local model via LM Studio / llama.cpp / vLLM / LocalAI

Any server that speaks `POST /v1/chat/completions` works with `local`.

```powershell
$env:AI_ORGANISM_BACKEND = "local"

# LM Studio (Local Server):
$env:AI_ORGANISM_LOCAL_BASE_URL = "http://127.0.0.1:1234/v1"
$env:AI_ORGANISM_LOCAL_MODEL    = "lmstudio-community/Meta-Llama-3.1-8B-Instruct-GGUF"

# llama.cpp:  llama-server -m model.gguf --host 127.0.0.1 --port 8080
$env:AI_ORGANISM_LOCAL_BASE_URL = "http://127.0.0.1:8080/v1"
$env:AI_ORGANISM_LOCAL_MODEL    = "local"   # llama.cpp ignores model id

# vLLM:  python -m vllm.entrypoints.openai.api_server --model meta-llama/Llama-3.1-8B-Instruct
$env:AI_ORGANISM_LOCAL_BASE_URL = "http://127.0.0.1:8000/v1"
$env:AI_ORGANISM_LOCAL_MODEL    = "meta-llama/Llama-3.1-8B-Instruct"
$env:AI_ORGANISM_LOCAL_API_KEY  = "anything"   # set if you launched vLLM with --api-key
```

> **Tip — model size matters more than backend.** AI Organism leans on instruction-following and tool-call formatting (`<tool_call>...</tool_call>`). 7-8B instruct models work; sub-3B models often miss the tool syntax. Start with `llama3.2`, `qwen2.5:7b-instruct`, `mistral:7b-instruct`, or larger.

> **Defaults:** if you set `AI_ORGANISM_BACKEND=local` with no other env vars, AI Organism connects to `http://127.0.0.1:11434/v1` with model `llama3.2` — i.e. a stock Ollama install Just Works.

Single-LLM-in-flight is enforced inside the process. If you'll run **multiple `ai-organism run` processes against the same DB**, also set:

```powershell
$env:AI_ORGANISM_GATEWAY_LOCK = "1"
```

This turns on a cross-process advisory lock in SQLite.

---

## 4. Bootstrap a company

Pick (or `mkdir`) a directory — this *is* the company.

```powershell
mkdir my-company; cd my-company
ai-organism init
```

`init` creates:

```
config/
  company.yaml          # mission, product brief, weights, thresholds
  roles/<role>.yaml     # one per role (ceo, cto, em, engineer, intern, ...)
  prompts/base.j2       # Jinja system-prompt template
data/
  ai_organism.sqlite          # central DB (WAL mode, FK on)
  .dashboard_token      # 64-hex secret for the web UI; chmod 600
  agents/               # populated as you hire
```

Open `config/company.yaml` and edit `mission` and `product_brief` to describe **what your company makes**. This is the most important configuration step — it goes into every agent's system prompt.

### 4a. Hire agents — two ways

**Option A — seed the default 8-agent org** (CEO → CTO/CPO/COO → EM → engineers + intern + auditor):

```powershell
ai-organism seed
```

**Option B — hire one at a time**, useful when you want a small org or custom shape:

```powershell
ai-organism hire ceo --name Ada
ai-organism hire cto --name Babbage --manager <ada-id>
ai-organism hire engineer --name Grace --manager <babbage-id>
```

`<role>` must match a file in `config/roles/`. `ai-organism org` prints the chart with IDs.

### 4b. Install a domain pack (optional)

Packs add specialist roles + tools. List, peek, install:

```powershell
ai-organism pack list
ai-organism pack show software
ai-organism pack install software       # --force to overwrite existing role yamls
```

Built-in packs:

- **software** — `qa_engineer`, `release_manager`; tools: `repo.snapshot`, `repo.commit`, `pr.draft`, `lint.check`, `tests.run`.
- **research** — `literature_scout`, `report_writer`; tools: `lit.search`, `cite.add`, `report.outline`.
- **ops** — `ops_lead`, `comms_specialist`; tools: `sop.create`, `sop.list`, `schedule.set`, `schedule.list`, `comms.template`.

After install, hire from the new role: `ai-organism hire qa_engineer --name Quincy --manager <em-id>`.

---

## 5. Direct the company

A directive is a message from the Founder. Default recipient is the highest-ranked active agent:

```powershell
ai-organism directive "Plan and ship a Chrome extension that summarizes PDFs."
ai-organism directive "Refactor the auth module" --to <agent-id>     # target a specific agent
```

Directives are persisted as `messages(kind='directive', sender_id=NULL)`. Agents see them in their inbox on their next turn.

---

## 6. Run the scheduler

A *turn* = one agent gets one LLM call (which may invoke tools). The scheduler picks the highest-priority agent each tick.

```powershell
ai-organism run --turns 10            # run 10 turns, then return
ai-organism run --turns 1000          # let it cook
```

Each line on stdout shows: turn #, agent, tokens, ms, tool checkmarks, and a 200-char preview of the agent's prose.

The run loop is **resumable**. Ctrl-C is safe; restart with `ai-organism run` and it continues. A crash mid-turn is recorded in `turn_runs`, swept on the next start, and visible as `turn.crashed` audit events.

To run continuously, just keep invoking `ai-organism run --turns N` (or run it under `nssm`/`systemd`/`Task Scheduler`).

---

## 7. Watch what's happening

### CLI

| Command                              | Shows |
|--------------------------------------|-------|
| `ai-organism status`                       | paused/shutdown flags, agent count, total turns, escalation count |
| `ai-organism org`                          | Org chart |
| `ai-organism tail --n 50`                  | Last 50 messages company-wide |
| `ai-organism tasks`                        | Open tasks (filter `--owner`, `--status`, `--tree <id>`) |
| `ai-organism agent show <id>`              | Agent record + direct reports |
| `ai-organism agent memory <id>`            | Print `core_memory.md` |
| `ai-organism agent logs <id> --n 50`       | Last 50 episodic events for the agent |
| `ai-organism replay --from-turn 1 --n 80`  | Interleaved turns + audit events from turn 1 forward |
| `ai-organism costs --days 7`               | Tokens per agent + per day, last 7 days |

### Web dashboard

```powershell
ai-organism web                                   # http://127.0.0.1:8765
ai-organism web --host 0.0.0.0 --allow-remote     # only when behind HTTPS / a reverse proxy
```

Auth: every `/control/*` and `/api/v1/*` route requires `Authorization: Bearer <token>` where `<token>` is the contents of `data/.dashboard_token`. The browser UI sends it for you after first paste.

Pages:

| Page          | What you can do |
|---------------|-----------------|
| `/`           | Counters, live tail of recent turns (HTMX poll), control buttons (pause/resume/shutdown), send directive form |
| `/org`        | Full chart + open vacancies |
| `/agent/{id}` | Per-agent: turns, KPIs, unread, core memory, last 10 episodic, reports |
| `/messages`   | Filter by `kind`, `agent`, `n` |
| `/escalations`| `kind='escalation'` to Founder |
| `/audit`      | Append-only audit log (JSON-aware renderer) |

---

## 8. Founder controls — pause, resume, shutdown

```powershell
ai-organism pause       # scheduler stops picking new agents on next tick
ai-organism resume      # …
ai-organism shutdown    # drain and exit at the next clean boundary
```

These are flags in `runtime_state` — no signals, no killing processes. Both CLI and dashboard set them. Safe to call any time; they'll be honored at the next tick.

---

## 9. Reviews, KPIs, promotions

AI Organism is built around **measurable promotion pressure**. The unit of accountability is the *period* (a window of `review_period_turns` turns; labels `P0001`, `P0002`, …).

### Cycle

```powershell
# 1. End-of-period: collect KPIs, optionally request manager reviews, finalize composites
ai-organism review-period run --period P0001 --request-managers

# 2. Apply promotion / demotion / fire decisions.
#    --fill also hires fresh agents into vacancies opened by firings.
ai-organism promotion run --period P0001 --fill

# 3. Sanity-check: scan peer reviews for collusion patterns
ai-organism audit run

# 4. Optional: tamper-check the audit log itself
ai-organism audit verify
```

### Composite score

Each agent's composite is a weighted sum of components defined in `company.yaml -> composite_weights`:

- `outcomes` — task close-rate (success vs abandoned)
- `manager_review` — score from their manager
- `peer_review` — average from siblings (blinded)
- `reports_growth` — applies to managers; growth in their report's outputs
- `founder_eval` — *your* ground-truth signal (see §10)

Thresholds in `company.yaml -> promotion_thresholds` decide actions:

| Composite ≥ `promote` | promoted up one rank |
| `demote` ≤ Composite < `promote` | held; possibly strike cleared |
| Composite < `demote` | demoted down one rank |
| Composite < `fire` two periods running | fired; memory archived to **estate** |

### Founder ground-truth

When you disagree with the system's score for an agent, override:

```powershell
ai-organism founder eval <agent-id> --period P0001 --score 0.85 --note "shipped the migration"
```

Score range is `-1.0 … 1.0`. As long as `composite_weights.founder_eval > 0`, this flows into the next finalize.

(There is also `ai-organism evaluate <agent-id> <score 0..1>` — older form, same idea, range 0..1.)

---

## 10. Human-in-the-loop tool approvals

Risky tools (configurable) can be queued for your approval before execution.

```powershell
ai-organism approval list                       # pending
ai-organism approval list --all                 # include decided
ai-organism approval approve 17 --note "ok"
ai-organism approval deny    18 --note "scope creep"
```

While an approval is pending, the agent's turn does **not** block — it just sees a "queued" result for that tool call.

---

## 11. Advanced features — proposals, estates, evolution, federation

These are advanced; ignore until you need them.

### Role proposals — agents rewriting their own role

Agents (with authority) can propose changes to their role yaml. Founder approves.

```powershell
ai-organism role proposals                      # list (filter --status pending|approved|rejected)
ai-organism role approve 3 --note "tighter scope"
ai-organism role reject  4 --note "no"
```

### Estates — memory inheritance from fired predecessors

When an agent is fired, their episodic log becomes a "memory estate" a successor can inherit.

```powershell
ai-organism estates list                        # available
ai-organism estates list --all                  # include sealed/adopted
ai-organism estates adopt 12 --by <new-agent-id> --mode full      # or --mode summary
ai-organism estates seal 12 --reason "compromised"
```

### Org evolution — KPI-driven structural changes

Propose (and optionally apply) splits/merges/new-roles based on a period's KPIs.

```powershell
ai-organism evolution run P0001                 # dry run
ai-organism evolution run P0001 --apply
```

Tunables live in `company.yaml -> evolution_*`.

### Federation — cross-company directives

Send a directive to a peer AI Organism instance over HTTP (peer must run `ai-organism web` with auth).

```powershell
ai-organism federation peer add --name partner --url https://partner/ --token <bearer>
ai-organism federation peer list
ai-organism federation send partner --body "Please review our spec." --subject "Review"
ai-organism federation outbox
```

---

## 12. Configuration cheatsheet — `config/company.yaml`

Most-used keys:

```yaml
name: "AI Organism Co."
mission: "Build the world's friendliest PDF summarizer."
product_brief: |
  Chrome extension. Two-click summary. Citations to source pages.
  Privacy: no upload by default.

review_period_turns: 50          # 50 turns per period
default_backend: ""              # optional fallback when no provider is saved and AI_ORGANISM_BACKEND is unset

# Composite weights — must be > 0 to count, renormalized internally
composite_weights:
  outcomes: 0.4
  manager_review: 0.2
  peer_review: 0.2
  reports_growth: 0.1
  founder_eval: 0.1

promotion_thresholds:
  promote: 0.80
  demote:  0.45
  fire:    0.30

# Scheduler priority weights
scheduler_weights:
  urgency: 1.0
  rank_inverse: 0.5
  staleness: 0.3
  pinned: 1.5

memory:
  core_soft_cap: 4000     # warn agent
  core_hard_cap: 8000     # refuse appends

# Budget / circuit breaker
tokens_per_day_global: 2000000
max_consecutive_failures: 5

# Org evolution
evolution_enabled: true
evolution_max_span: 6
evolution_min_span: 2
```

`config/roles/<role>.yaml` controls per-role authority and tool access:

```yaml
role: senior_engineer
rank: 4                          # 1=founder, 2=ceo, 3=cxo/em, 4=lead, 5=ic, 6=intern
system_prompt_template: prompts/base.j2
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

`tools` are **glob whitelists** — `Runtime.run_turn` denies any tool that doesn't match.

---

## 13. Where data lives

```
my-company/
├── config/                       # you own this
│   ├── company.yaml
│   ├── roles/*.yaml
│   └── prompts/base.j2
└── data/                         # AI Organism owns this
    ├── ai_organism.sqlite              # source of truth (WAL)
    ├── .dashboard_token          # 64-hex; keep secret
    └── agents/<agent-id>/
        ├── core_memory.md        # working memory (markdown, capped)
        ├── episodic.sqlite       # per-agent episodic log + FTS5
        └── workspace/            # the ONLY place fs.* / shell.exec may write
```

Everything an agent sees outside its memory comes from SQLite. Everything an agent writes to the filesystem is sandboxed to its own `workspace/`. Path-traversal attempts raise `SandboxError`.

---

## 14. The tools an agent can call

Agents write `<tool_call name="…">` blocks with one `<arg>` per argument (see the [architecture guide](GUIDE.md#21-built-in-tool-reference)). Built-ins:

| Group       | Tools |
|-------------|-------|
| `memory.*`  | `core_read`, `core_append`, `core_compact`, `search` (FTS over episodic) |
| `message.*` | `send` (to=agent_id or `founder`), `inbox` (cursor-aware) |
| `founder.*` | `escalate` (writes `kind='escalation'` to you) |
| `task.*`    | `create`, `assign`, `close`, `list`, `tree` (with parent/child rollup) |
| `review.*`  | `manager`, `peer` (blinded; siblings only) |
| `fs.*`      | `read`, `write`, `list` (sandboxed; 1 MB read cap) |
| `shell.*`   | `exec` (15s default timeout, whitelisted env, `cwd=workspace`) |
| pack `repo.*`, `pr.*`, `lint.*`, `tests.*` | software pack |
| pack `lit.*`, `cite.*`, `report.*`         | research pack |
| pack `sop.*`, `schedule.*`, `comms.*`      | ops pack |

You don't invoke these — agents do. You *gate* them via `tools:` globs in role yamls and via the approval queue.

---

## 15. Common workflows

### A. Greenfield project, 30-minute test drive

```powershell
mkdir demo; cd demo
$env:AI_ORGANISM_BACKEND = "gemini"   # free key: https://aistudio.google.com/app/apikey
$env:GEMINI_API_KEY = "AIza..."
ai-organism init
ai-organism seed
ai-organism directive "Plan a Chrome extension that summarizes PDFs."
ai-organism run --turns 30
ai-organism web                       # browse to http://127.0.0.1:8765
```

### B. Real LLM, ongoing operation

```powershell
$env:AI_ORGANISM_BACKEND = "openai"
$env:OPENAI_API_KEY = "sk-..."
$env:AI_ORGANISM_GATEWAY_LOCK = "1"
ai-organism run --turns 500
# in another terminal:
ai-organism web
```

### C. End-of-period cycle

```powershell
ai-organism review-period run --period P0001 --request-managers
ai-organism run --turns 20                                       # let managers actually review
ai-organism review-period run --period P0001                     # finalize composites
ai-organism promotion run --period P0001 --fill
ai-organism audit run
ai-organism audit verify
```

### D. Investigate a bad turn

```powershell
ai-organism tail --n 100
ai-organism replay --from-turn 412 --n 50
ai-organism agent logs <agent-id> --n 30
ai-organism agent memory <agent-id>
```

### E. Move a company to another machine

```powershell
# on machine 1
tar czf my-company.tgz my-company/

# on machine 2 (Python ≥ 3.11, AI Organism installed)
tar xzf my-company.tgz
cd my-company
ai-organism run --turns 100             # picks up exactly where it left off
```

---

## 16. Troubleshooting

| Symptom                                          | Try |
|--------------------------------------------------|-----|
| `ai-organism run` says "no active agents; stopping"    | `ai-organism seed` or `ai-organism hire`. |
| `local LLM server unreachable at ...`             | Start your local server (`ollama serve`, LM Studio "Start Server", `llama-server …`). Verify the URL by curling `<base>/models`. |
| Ollama returns 404, model not found                | `ollama pull <model>` first. The error message tells you the exact command. |
| Local model emits prose but no `<tool_call>` blocks | Model is too small / not instruction-tuned. Try a 7B+ instruct model (`llama3.2`, `qwen2.5:7b-instruct`, `mistral:7b-instruct`). |
| `ai-organism web` says "missing dependency"            | `pip install 'ai-organism[dashboard]'`. |
| Dashboard 401s                                    | Token at `data/.dashboard_token`; send `Authorization: Bearer <token>`. |
| Two `ai-organism run` processes drift                   | Set `AI_ORGANISM_GATEWAY_LOCK=1` in both shells. |
| Agent stuck appending core memory                 | Hit `core_hard_cap`; raise it in `company.yaml -> memory` or `core_compact`. |
| Tool calls failing with `SandboxError`            | Agent tried to write outside its `workspace/`. Look at the audit row. |
| Last turn crashed mid-flight                      | Just `ai-organism run` again. The sweeper marks it as `turn.crashed` and continues. |
| Audit log integrity question                      | `ai-organism audit verify` walks the hash chain. |
| Want to wipe and start over                       | Delete `data/`. `config/` survives. Re-run `ai-organism init`. |

---

## 17. Glossary (Founder edition)

- **Directive** — a message from you to an agent. Persisted; agent sees it next turn.
- **Turn** — one LLM call for one agent. Single in-flight per process.
- **Period** — `review_period_turns` turns. Labelled `P0001`, `P0002`, …
- **Composite** — 0–1 weighted score of an agent's last period. Drives promote/demote/fire.
- **Strike** — failure marker; two consecutive ⇒ fire.
- **Vacancy** — open `(role, rank, manager_id)` slot. `--fill` re-hires.
- **Estate** — episodic memory of a fired agent, optionally adoptable by a successor.
- **Workspace** — `data/agents/<id>/workspace/` — only writable area for tools.
- **Sandbox** — pre-flight check that any path argument resolves inside the workspace.
- **Audit log** — append-only, hash-chained record of every action. `ai-organism audit verify` checks it.

---

## 18. Reading further

- [`docs/GUIDE.md`](GUIDE.md) — internal architecture, schemas, hot path. Read if you want to extend AI Organism.
- `ai-organism --help`, `ai-organism <command> --help` — every flag, always current.

---

*If anything in this guide disagrees with the code, the code wins. File an issue or, better, fix the guide.*

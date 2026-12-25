# Getting Started with AI Organism

> **AI Organism** is a self-organizing AI company you run from your terminal. You're the
> **Founder** — you set goals. A hierarchy of AI agents does the rest: planning,
> building, reviewing each other, and reporting back.

This guide takes you from zero to a running AI company. The only thing you need
besides Python is an LLM to power the agents — and a **free Google AI Studio
key** (no credit card) covers that; the dashboard's setup guide walks you
through getting one.

> **A note on the commands below:** examples use PowerShell (Windows).
> On macOS/Linux, replace `$env:NAME = "value"` with `export NAME=value`.

---

## Contents

1. [Install](#1-install)
2. [Run it (5 minutes)](#2-run-it-5-minutes)
3. [Choosing a model backend](#3-choosing-a-model-backend)
4. [Understanding the org chart](#4-understanding-the-org-chart)
5. [The day-to-day commands](#5-the-day-to-day-commands)
6. [The web dashboard](#6-the-web-dashboard)
7. [Reviews, promotions & firing](#7-reviews-promotions--firing)
8. [Domain packs](#8-domain-packs)
9. [Configuration](#9-configuration)
10. [Advanced features](#10-advanced-features)
11. [Troubleshooting](#11-troubleshooting)
12. [Full command reference](#12-full-command-reference)

---

## 1. Install

You need **Python 3.11 or newer**. Then, from the project folder:

```powershell
python -m pip install -e ".[dev,dashboard]"
```

Check it worked:

```powershell
ai-organism --help
```

You should see the list of commands. If you get *"command not found"*, your Python
Scripts folder isn't on your PATH — either add it, or run commands as
`python -m ai-organism ...`.

---

## 2. Run it (5 minutes)

### Step 1 — create a company

```powershell
mkdir my-company
cd my-company
ai-organism init
```

This creates two folders in the current directory:

- `config/` — your company settings and role definitions (edit these)
- `data/` — the SQLite database, agent memory, and a secret dashboard token

> One folder = one company. Copy the folder to move or back up the whole company.

### Step 2 — hire a team

```powershell
ai-organism seed
```

This hires a default 8-agent organization:

```
Founder (you)
└── Ada (CEO)
    ├── Hopper (CTO)
    │   ├── Lovelace (Engineering Manager)
    │   │   ├── Turing (Senior Engineer)
    │   │   └── Babbage (Engineer)
    │   │       └── Bell (Intern)
    │   └── Dijkstra (Research Lead)
    └── Knuth (COO)
```

(Prefer to build it yourself? Use `ai-organism hire ceo --name Ada`, then
`ai-organism hire cto --name Hopper --manager ada`, and so on.)

### Step 3 — connect a brain

Every agent thinks on one language model, and the easiest way to connect one
is the dashboard's guided setup:

```powershell
ai-organism web        # opens http://127.0.0.1:8765 → the setup guide
```

A fresh company lands on **/welcome**, which walks you through it. If you don't
have a paid API key, choose **Google Gemini**: the guide links you to
[Google AI Studio](https://aistudio.google.com/app/apikey), where any Google
account gets a **free API key** with a generous daily allowance — no credit
card. Paste the key, hit *Save & test*, done. (Anthropic, OpenAI, DeepSeek,
Kimi, GLM, Qwen and local servers like Ollama all work too — see
[section 3](#3-choosing-a-model-backend).)

### Step 4 — give it a goal

```powershell
ai-organism directive "Plan a Chrome extension that summarizes PDFs."
```

This sends a message to the CEO, who will delegate it down the chain.

### Step 5 — let the agents work

```powershell
ai-organism run --turns 12
```

A **turn** is one agent getting one model call. The scheduler decides who goes next
based on who has unread messages, their rank, and how long they've been idle.

### Step 6 — see what happened

```powershell
ai-organism status     # headline numbers
ai-organism org        # current org chart
ai-organism tail       # recent messages between agents
ai-organism web        # open the dashboard (next: http://127.0.0.1:8765)
```

That's the core loop: **init → seed → connect a brain → directive → run → inspect.**

> Want to see a fully-lived organism without spending a single token? Run
> `ai-organism demo` in a fresh folder — it fast-forwards a believable, already
> evolved company you can browse in the dashboard, completely offline.

---

## 3. Choosing a model backend

The dashboard's **Settings** page (or the `/welcome` setup guide) is the
easiest way to pick a provider — keys are stored in your OS keyring when
available. If you prefer environment variables, set `AI_ORGANISM_BACKEND`
before running any `ai-organism` command.

| Backend  | Use it for | Setup |
|----------|------------|-------|
| `gemini` | **Free-tier start** — key from [Google AI Studio](https://aistudio.google.com/app/apikey) | `GEMINI_API_KEY` |
| `anthropic` | Claude models | `ANTHROPIC_API_KEY` |
| `openai` | Hosted OpenAI / Azure / OpenRouter | `OPENAI_API_KEY` (+ optional `OPENAI_BASE_URL`, `OPENAI_MODEL`) |
| `deepseek` / `kimi` / `glm` / `qwen` | Other hosted providers | the provider's key env var |
| `local`  | OpenAI-compatible local servers (LM Studio, vLLM, llama.cpp, Ollama `/v1`) | `AI_ORGANISM_LOCAL_BASE_URL`, `AI_ORGANISM_LOCAL_MODEL` |
| `ollama` | Native Ollama API | `AI_ORGANISM_LOCAL_BASE_URL`, `AI_ORGANISM_LOCAL_MODEL` |

### Use your Claude or ChatGPT account

If you pay for Claude or ChatGPT, you can use that plan instead of an API key.
The app does this by running the vendor's own command-line tool, which you sign
in to yourself:

| Account | Set up once | Then |
|---------|-------------|------|
| Claude  | Install [Claude Code](https://code.claude.com/docs), run `claude`, sign in | `AI_ORGANISM_BACKEND=claude-cli` |
| ChatGPT | `npm i -g @openai/codex`, run `codex login`, choose ChatGPT | `AI_ORGANISM_BACKEND=codex-cli` |

Or choose the account in the dashboard under Settings. Optional variables:
`AI_ORGANISM_CLAUDE_MODEL` (`sonnet`, `opus`, `haiku`), `AI_ORGANISM_CODEX_MODEL`,
`AI_ORGANISM_CLAUDE_BIN` / `AI_ORGANISM_CODEX_BIN` (path to the program) and
`AI_ORGANISM_CLI_TIMEOUT` (seconds, default 600).

Good to know:

- There is no login page inside AI Organism, on purpose. Anthropic does not let
  other apps offer Claude login or handle its credentials
  ([its rules](https://code.claude.com/docs/en/legal-and-compliance)). Signing in
  to the unmodified tool yourself is fine.
- It is for running your own company on your own machine. If other people use
  your company, use an API key. Playground visitors never get these providers.
- Every turn counts against your plan's limits, and a company uses several turns
  per request. Vendors can change what plans cover.
- If `ANTHROPIC_API_KEY` is set, Claude Code may bill that key instead of using
  your plan. Unset it if you want the plan.

**Google Gemini (free tier):**

```powershell
$env:AI_ORGANISM_BACKEND = "gemini"
$env:GEMINI_API_KEY = "AIza..."
```

**Hosted OpenAI:**

```powershell
$env:AI_ORGANISM_BACKEND  = "openai"
$env:OPENAI_API_KEY = "sk-..."
$env:OPENAI_MODEL   = "gpt-4o-mini"
```

**Local model (Ollama):**

```powershell
$env:AI_ORGANISM_BACKEND        = "local"
$env:AI_ORGANISM_LOCAL_BASE_URL = "http://127.0.0.1:11434/v1"
$env:AI_ORGANISM_LOCAL_MODEL    = "llama3.2"
```

---

## 4. Understanding the org chart

Agents are ranked by authority (lower rank = more authority):

| Rank | Roles | Responsibility |
|------|-------|----------------|
| 1 | CEO | Top-level planning; delegates to everyone |
| 2 | CTO, COO, Auditor | Lead divisions; review direct reports |
| 3 | Engineering Manager, Research Lead | Manage individual contributors |
| 4 | Senior Engineer | Execute work; mentor juniors |
| 5 | Engineer | Execute assigned work |
| 6 | Intern | Lowest rank; learning |

Every agent has four things:

- **Role** — a system prompt defining their job and authority
- **Core memory** — a persistent notebook (their long-term memory)
- **Episodic memory** — a searchable log of everything they've done
- **Tools** — exactly what they're allowed to do (send messages, create tasks, …)

---

## 5. The day-to-day commands

| Command | What it does |
|---------|--------------|
| `ai-organism directive "..."` | Give the CEO a new goal |
| `ai-organism run --turns N` | Run N turns (one model call each) |
| `ai-organism status` | Paused/shutdown flags + headline counts |
| `ai-organism org` | Print the org chart |
| `ai-organism tail --n 20` | Show the last 20 messages |
| `ai-organism agent show <name>` | An agent's role, rank, manager |
| `ai-organism agent memory <name>` | Read an agent's core memory |
| `ai-organism agent logs <name>` | An agent's episodic log |
| `ai-organism replay --from-turn 1` | Replay the timeline from a given turn |
| `ai-organism pause` / `ai-organism resume` | Stop / restart the scheduler |
| `ai-organism costs` | Token spending per agent and per day |

---

## 6. The web dashboard

```powershell
ai-organism web
```

Then open **http://127.0.0.1:8765**. Pages:

- **/** — live turn-by-turn stream, plus pause/resume and a directive box
- **/org** — the org chart
- **/agent/&lt;name&gt;** — one agent's memory, turns, and messages
- **/messages** — full message history with filters
- **/escalations** — questions agents have sent up to you
- **/audit** — the complete, tamper-evident action log

**Login:** the dashboard is protected by a token in `data/.dashboard_token`. Paste it
on first visit. (Keep that file secret — never commit it.)

---

## 7. Reviews, promotions & firing

Agents are scored periodically, then promoted or removed based on performance.

### Score everyone

```powershell
ai-organism review-period run --period P0001
```

Each agent gets a composite score (0–1) from:

| Component | Weight | Source |
|-----------|--------|--------|
| Outcomes | 40% | Tasks they closed |
| Manager review | 25% | Their manager's rating |
| Peer review | 20% | Blinded ratings from peers |
| Reports growth | 15% | Growth of the team they manage |
| Founder evaluation | 0%* | Your own override score |

\* Set the `founder_eval` weight above 0 in config to add your own ground-truth oversight.

### Apply the consequences

```powershell
ai-organism promotion run --period P0001
```

| Score | Outcome |
|-------|---------|
| ≥ 0.75 | **Promote** (if a higher slot is open) |
| 0.30 – 0.75 | No change |
| 0.20 – 0.30 | **Demote** to a lower role |
| < 0.20 | **Strike** — a second strike in a row means **fired** |

When an agent is fired, their memory is archived (not deleted), their reports move
up to their manager, and a vacancy opens for an automatic re-hire.

> Use any label you like for `--period` (e.g. `P0001`, `P0002`, …) to keep cycles
> separate.

---

## 8. Domain packs

Packs add specialized roles and tools for a kind of work:

| Pack | Adds |
|------|------|
| `software` | Repo browsing, tests, pull-request drafts, linting |
| `research` | Literature search, citations, report outlines |
| `ops` | SOPs, scheduling, comms templates |

```powershell
ai-organism pack list             # see what's available
ai-organism pack show software    # inspect a pack
ai-organism pack install software # add it to your company
```

---

## 9. Configuration

Edit `config/company.yaml` to tune your company:

```yaml
name: "My AI Startup"
mission: "Build the best invoicing SaaS for small businesses"
product_brief: "Invoice automation with Stripe, PDF generation, payment reminders"
review_period_turns: 50         # turns between review cycles
default_backend: "openai"       # gemini | anthropic | openai | local | ollama | ...
tokens_per_day_global: 100000   # 0 = unlimited

promotion_thresholds:           # score cutoffs
  promote: 0.75
  demote: 0.30
  fire: 0.20

scheduler_weights:              # who the scheduler picks next
  urgency: 2.0
  rank_inverse: 1.0
  staleness: 1.5
  pinned: 10.0

memory:                         # core-memory size limits (characters)
  core_soft_cap: 4000
  core_hard_cap: 8000

hitl_enabled: true              # ask before risky tool calls (see below)
shell_auto_approve: [python, python3, pytest, node]   # run without asking
shell_tools_enabled: true       # false = agents run no code at all
run_before_done: true           # code must have been run before it is delivered
evidence_required: true         # require proof to mark a task "done"
stall_turns: 2                  # set a stuck agent aside after this many turns
```

Every value has a sensible default, so you only set what you want to change.

---

## 10. Advanced features

Most of these are off by default — turn them on when you need them.

### Human-in-the-loop (HITL) approvals
High-impact tools (`federation.send`, `role.propose`, `memory.adopt`, and any
program not listed in `shell_auto_approve`) wait for your approval before they
run:

```powershell
ai-organism approval list           # see pending tool calls
ai-organism approval approve 5      # let one proceed
ai-organism approval deny 6 --note "too risky"
```

### Self-rewriting roles
Agents can propose edits to their own role definitions; you approve or reject:

```powershell
ai-organism role proposals          # list pending proposals
ai-organism role approve 3          # accept proposal #3
ai-organism role reject 4 --note "out of scope"
```

### Org evolution (split/merge teams, new roles)
Enable `evolution_enabled: true` in config, then:

```powershell
ai-organism evolution run P0001            # propose actions for a period
ai-organism evolution run P0001 --apply    # and apply them
```

### Memory inheritance
A fired agent's knowledge can be handed to their successor:

```powershell
ai-organism estates list                       # archived memories available
ai-organism estates adopt 12 --by new-hire-1   # transfer into a successor
```

### Cross-company federation
Two AI Organism instances can trade work over HTTP:

```powershell
ai-organism federation peer add --name partner --url https://partner.example.com --token "..."
ai-organism federation send partner --body "Please review our API spec."
```

### Backup & restore

```powershell
ai-organism backup --to ..\backups\company.sqlite
ai-organism restore --from ..\backups\company.sqlite
```

---

## 11. Troubleshooting

| Problem | Fix |
|---------|-----|
| `ai-organism: command not found` | Add Python's Scripts dir to PATH, or run `python -m ai-organism` |
| Dashboard shows 401 | Paste the token from `data/.dashboard_token` in the browser |
| `no active agents` | Run `ai-organism seed` first (check with `ai-organism status`) |
| Agents produce nothing useful | No provider connected — open the dashboard's setup guide (`/welcome`) or Settings |
| `Token budget exceeded` | Raise `tokens_per_day_global` in `company.yaml` (0 = unlimited) |
| OpenAI errors | Confirm `OPENAI_API_KEY` is set and valid |
| `BackendTrippedError` | Too many model failures in a row — wait for the cooldown or restart |
| Process killed mid-turn | Just restart — AI Organism resumes cleanly from the database |

**Start completely fresh** (keeps `config/`, wipes all data):

```powershell
Remove-Item -Recurse data
ai-organism init
ai-organism seed
```

---

## 12. Full command reference

Run `ai-organism --help` for the live list, or `ai-organism <command> --help` for any command's
options. The main groups:

- **Lifecycle:** `init`, `seed`, `hire`, `fire`, `directive`, `run`
- **Inspect:** `status`, `org`, `tail`, `tasks`, `agent`, `replay`, `costs`
- **Control:** `pause`, `resume`, `shutdown`, `web`
- **Performance:** `review-period`, `promotion`, `audit`, `evaluate`
- **Extend:** `pack`, `role`, `evolution`, `estates`, `federation`
- **Operate:** `approval`, `backup`, `restore`

---

## Example end-to-end session

```powershell
$env:AI_ORGANISM_BACKEND  = "openai"
$env:OPENAI_API_KEY = "sk-..."

mkdir invoice-saas; cd invoice-saas
ai-organism init
ai-organism seed
ai-organism pack install software

ai-organism directive "Build an invoicing SaaS: create invoices, send payment reminders, integrate Stripe, generate PDF invoices."
ai-organism run --turns 100
ai-organism web                              # watch it unfold

ai-organism review-period run --period P0001 # score the team
ai-organism promotion run --period P0001     # promote/fire based on results
ai-organism run --turns 100                  # continue with the evolved team
```

---

*Happy founding. 🚀 Your AI company is one directive away.*

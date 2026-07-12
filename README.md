<h1>🧬 AI Organism</h1>

> **A living AI company you run from your terminal.** Not a chatbot, not a workflow —
> a self-organizing population of agents that works, evolves, and reports to you.

You are the **Founder**. You type a goal. A hierarchy of AI agents — a CEO, a CTO,
managers, engineers, interns — plans it, splits the work, does it, reviews each
other, and reports back to you. Every agent shares the *same* language model; what
makes them different is their **role, their memory, and the pressure to perform**.
Good agents get promoted. Bad ones get fired. New ones get **bred** from the DNA of
the best performers to fill the gaps.

It behaves like something alive. It has a **heartbeat** (the rate it takes turns), a
**metabolism** (the tokens it burns), a **vitality** score you can watch rise and
fall, and an **evolutionary lineage** — each generation of agents carries forward the
genome of the ones that came before. Run `ai-organism vitals` (or open the dashboard)
and you read it the way you'd read vital signs off a living thing.

All of it runs on your machine and is saved to a local database, so you can stop it,
restart it, and watch the whole thing replay.

```
   ◷  STEADY        ♥ 1.2 beats/min · active
   Vitality   ██████████████░░░░░░  62%
   Metabolism 5,139 tok/min     Evolution  generation 3
   Cells      8 agents / 8 organs   Adaptation  74%
```

---

## See it alive in 20 seconds (no API key needed)

Want the full picture immediately? One command fast-forwards a thriving, *already-
evolved* organism — generations of bred genomes, finished work, a stream of life
events and a climbing heartbeat — then open the dashboard:

```powershell
python -m pip install -e ".[dev,dashboard]"
mkdir my-company; cd my-company
ai-organism demo          # populate a living, evolved company (offline)
ai-organism web           # open http://127.0.0.1:8765 — try Organism, Evolution & Lineage
```

## Or build one yourself in a few minutes

A brand-new company opens with a **guided setup** in the dashboard: name your
company, connect a brain, optionally hook up a GitHub repo, and send your first
directive. If you don't have a paid API key, the guide points you at
**Google AI Studio**, which hands out a free Gemini key with a generous daily
allowance — no credit card.

```powershell
# 1. Install
python -m pip install -e ".[dev,dashboard]"

# 2. Create a company in a fresh folder
mkdir my-company; cd my-company
ai-organism init          # sets up config/ and data/
ai-organism seed          # hires a default 8-agent org

# 3. Open the dashboard — the setup guide takes it from here
ai-organism web           # http://127.0.0.1:8765 → guided setup (/welcome)

# 4. Or drive it from the terminal once a provider is connected
ai-organism directive "Plan a Chrome extension that summarizes PDFs."
ai-organism run --turns 12
ai-organism status        # headline numbers
ai-organism tail          # messages between agents
```

That's the whole loop: **init → seed → connect a brain → directive → run → inspect.**

---

## Choosing a brain

Every supported provider can be configured from the dashboard's **Settings**
page (or the setup guide) — no environment variables needed. Keys are stored in
your OS keyring when available, never in config files.

| Provider | Notes |
|----------|-------|
| **Google Gemini** | **Free API key** from [Google AI Studio](https://aistudio.google.com/app/apikey) — the easiest way to start |
| Anthropic (Claude), OpenAI (GPT), DeepSeek, Kimi, GLM, Qwen | Paste the provider's API key |
| Any local OpenAI-compatible server | LM Studio, vLLM, llama.cpp, Ollama's `/v1` — no key |
| Ollama (native) | `ollama serve` — no key |

Prefer the terminal? `AI_ORGANISM_BACKEND` plus the provider's key env var
(e.g. `GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`) still works:

```powershell
$env:AI_ORGANISM_BACKEND = "gemini"
$env:GEMINI_API_KEY = "AIza..."
```

> On macOS/Linux, swap the `$env:NAME = "value"` lines for `export NAME=value`.

---

## What you can do

Once a company is running, these are the commands you'll reach for most:

| Command | What it does |
|---------|--------------|
| `ai-organism demo` | Populate a thriving, evolved demo organism (offline, no key) |
| `ai-organism directive "..."` | Give the CEO a new goal |
| `ai-organism run --turns N` | Let agents work for N turns (one LLM call each) |
| `ai-organism vitals` | Read the organism's vital signs — pulse, metabolism, vitality, evolution |
| `ai-organism tiers` | Model tiers — which brain each rank thinks on, and what it costs |
| `ai-organism economy` | Energy balances — who's fed, who's hungry, who's starving |
| `ai-organism sleep` | Let agents dream — consolidate episodic memory into durable lessons |
| `ai-organism briefing` | Read the CEO's daily report — `--reply "..."` to steer the company |
| `ai-organism habitat status` | The real repo the company maintains, and each agent's working copy |
| `ai-organism habitat issues --as-tasks` | Turn the repo's open GitHub issues into tasks |
| `ai-organism habitat prs --merge-green` | Open PRs + CI verdicts — and land every green work branch |
| `ai-organism maintain` | The overnight loop in one command: ingest issues → work the budget → brief you |
| `ai-organism publish <task> <target>` | Ship a done task's deliverables to a folder or webhook target |
| `ai-organism population` | Read the ecosystem — carrying capacity, crowding, and selection pressure |
| `ai-organism diversity` | Per-role genetic diversity and the adaptive mutation it drives |
| `ai-organism niche` | Read each role as an ecological niche — demand, throughput, verdict |
| `ai-organism evolution-curve` | Chart mean genome fitness by generation — is the breeding compounding? |
| `ai-organism status` | Paused/shutdown flags + headline counts |
| `ai-organism org` | Print the current org chart |
| `ai-organism tail` | Recent messages between agents |
| `ai-organism deliverables` | Files your company shipped — also in the dashboard's **Work** & **Deliverables** views |
| `ai-organism agent memory <name>` | Read an agent's long-term memory |
| `ai-organism replay --from-turn 1` | Replay the whole timeline |
| `ai-organism web` | Live Founder dashboard — incl. the **Ecosystem** view (capacity, niches, diversity) |
| `ai-organism pause` / `ai-organism resume` | Stop / restart the scheduler |
| `ai-organism playground` | Host a public multi-tenant demo — a read-only tour organism greets visitors, they found their own company in the browser, sign up (email + password) to own it permanently, and share 👀 spectator links ([hosting guide](docs/HOSTING.md)) |

Run `ai-organism --help` (or `ai-organism <command> --help`) to see everything.

👉 **New here? Read the [Getting Started guide](GETTING_STARTED.md)** — a friendly,
step-by-step walkthrough with examples.

---

## How it works (the short version)

```
        You (the Founder)
          │  directives ↓     ↑ escalations
   ┌──────┴───────────────────────────┐
   │  Scheduler  — picks one agent     │
   │  Runtime    — builds its prompt,  │
   │               calls the model,    │
   │               runs its tools      │
   │  Gateway    — one LLM call at a   │
   │               time, with budgets  │
   └──────────────┬────────────────────┘
                  │
        SQLite database (everything is saved)
```

- **One model, many roles.** The CEO and the intern call the same LLM. Their
  behavior diverges because of their role prompt, their accumulated memory, and
  the tools they're allowed to use.
- **One thing at a time.** A single worker makes one LLM call at a time, so there
  are no race conditions and spending stays predictable.
- **Nothing is lost.** Agents, messages, tasks, reviews, and an audit log all live
  in SQLite. Kill the process and restart — every agent picks up where it left off.
- **Performance has consequences.** Each review period scores agents on KPIs and
  peer/manager reviews; the engine promotes, demotes, or fires accordingly.
- **It evolves.** Fired roles are re-filled by *breeding* a new genome from the
  highest-fitness performers — crossover plus mutation over a structured "DNA" of
  principles, heuristics, and hard-won anti-patterns. Generations accumulate.
- **It self-regulates.** Selection runs inside an ecosystem: the token budget is
  the **carrying capacity**, mortality is **density-dependent** (fierce when
  crowded, relaxed when there's energy to spare), and an **extinction floor** plus
  **niche protection** mean a bad stretch prunes the weakest without ever wiping
  the company or losing the last of a role. See `ai-organism population`.
- **It reports to you.** Once a day the CEO delivers a briefing — what
  shipped, org changes, health, and everything blocked on your decision —
  as a chat message you can reply to; your reply becomes the CEO's next
  marching orders. See `ai-organism briefing`.
- **It can live in a real repository.** Connect a repo and a fine-grained
  token (dashboard → **Settings → GitHub Habitat**, or `habitat:` in
  company.yaml) and agents clone it into their sandboxes, work on prefixed
  branches, commit under their own names, and ship actual pull requests —
  with every push and PR gated behind Founder approval, and open GitHub
  issues ingestible as tasks. Tokens are stored per-company (keyring/DB),
  so every company — including each playground tenant — brings its own
  GitHub. See `ai-organism habitat status`.
- **It can merge its own work.** Set `habitat.allow_merge: true` and CI
  becomes the code reviewer: `pr.status` reads a PR's checks, `pr.merge`
  lands it on the default branch only when every check is green (and only
  from the org's own work branches). `ai-organism habitat prs --merge-green`
  sweeps the whole queue. Issues in → branches worked → PRs opened → CI
  green → merged, with no human in the diff.
- **Red PRs heal themselves — within a budget.** The round-trip turns a
  failing PR into a bounded repair task: the agent reads `pr.feedback`
  (failing-check output + review comments, one capped read) and pushes
  fixes to the same branch. At most `habitat.max_fix_attempts` (default 2)
  repairs are ever attempted per PR — then it stops burning tokens and
  waits for you, marked "needs you" on the Habitat view.
- **It ships beyond the repo.** Declare `publish_targets:` (folders or
  webhooks) and agents push finished deliverables out of the nest with
  `task.publish` — a docs folder, a shared drive, Slack/Discord/your API.
  Webhooks post only to Founder-configured URLs marked `trusted: true`.
- **You can watch it act — and what it costs.** The dashboard's **Habitat**
  view shows every push, PR, merge and publish (with live CI verdicts and
  each agent's working copy), and the **Economy** view prices the
  metabolism: tokens (and dollars, via `price_per_1k_tokens`) against
  tasks verified done — cost per finished thing, per agent.
- **It works deep, not just often.** Coordination turns stay small, but an
  agent that *owns* a live task gets a **deep-work session** — a much longer
  tool loop with a bigger token budget — so real engineering (edit → run →
  verify → close with evidence) finishes inside one turn instead of dribbling
  across many. Machine-checkable tasks carry a `verify_cmd`, and the
  **verification** vital tracks how much "done" work a machine actually
  confirmed.
- **Brains match rank.** With `model_tiers`, the CEO thinks on a frontier
  model while interns run on a cheap local one — and a promotion literally
  upgrades an agent's brain. Each tier has a metabolic cost multiplier, so
  a bigger brain must earn its keep. Configure it visually on the
  dashboard (**Settings → Model Tiers**, with a live rank ladder) or in
  `company.yaml`. See `ai-organism tiers`.
- **It has an economy.** Turn on `economy.enabled` and tokens become
  currency: every turn burns energy (weighted by brain tier), task bounties
  move it — escrowed from the creator, paid on delivery — and the Founder's
  directives are the only inflow. Agents that run deep into debt **starve**
  and join the fire candidates, under the same population guards as every
  other death. See `ai-organism economy`.
- **It sleeps and dreams.** When there's no work, agents consolidate: a
  small "dream" pass replays recent episodic memory and distills durable
  lessons into the core memory they carry into every future turn — learning
  without dying. See `ai-organism sleep`.
- **It keeps exploring.** Because selection consumes diversity, the breeder
  **adapts its mutation rate** to each role's genetic diversity and fitness
  trend — mutating harder to explore when a gene pool converges or plateaus, and
  settling down to exploit when it's varied and improving. See
  `ai-organism diversity`.
- **It grows and prunes by niche.** Roles are species: when one's work piles up
  and there's energy to spare, the organism **grows** that specialty; when a
  role's work dries up, its niche has collapsed and it's **retired** — never
  below the minimum viable population. See `ai-organism niche`.

### Vital signs

Because everything is recorded, AI Organism can show you its state the way you'd
read a living thing — one composite **vitality** (0–100) plus the signals beneath it:

| Sign | What it measures |
|------|------------------|
| **Pulse** | Turns per minute — the heartbeat. `flatline → resting → active → racing` |
| **Metabolism** | Tokens burned per minute — the energy expenditure |
| **Vitality** | A weighted blend of throughput, roster stability, responsiveness, and living within budget |
| **Evolution** | The deepest genome generation reached, and mean genome fitness (*adaptation*) |
| **Stress** | Escalations, pending approvals, and over-budget pressure — the organism's temperature |

The state machine reads `dormant → awakening → thriving / steady / strained → feverish`.
See it live with `ai-organism vitals`, on the dashboard's Overview, or as JSON at
`GET /api/v1/vitals` for your own monitoring.

For the full architecture, see [`docs/GUIDE.md`](docs/GUIDE.md). To *use* AI Organism as a
Founder, see [`docs/USER_GUIDE.md`](docs/USER_GUIDE.md).

---

## Requirements

- **Python 3.11 or newer**
- An LLM to power the agents: a hosted API key (Google AI Studio hands out free Gemini keys) or a local LLM server.

## Contributing

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).
Commits must be signed off (DCO): `git commit -s`.

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).

Copyright © 2024–2026 Aaryan Bobde and the AI Organism contributors.
The "AI Organism" name and branding are trademarks of Aaryan Bobde
and are not covered by the Apache-2.0 license.

Contact (including commercial inquiries): **theaiorganism@gmail.com**

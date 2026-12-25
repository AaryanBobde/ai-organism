<h1 align="center">🧬 AI Organism</h1>

<p align="center">
  <b>A living AI company you run from your terminal.</b><br>
  Give it a goal. Watch it hire, work, evolve — and report back to you.
</p>

![The Founder dashboard — a thriving organism, four generations deep](docs/assets/overview.png)

You are the **Founder**. You type a directive; a hierarchy of AI agents — a CEO,
a CTO, managers, engineers, interns — plans it, splits the work, does it, reviews
each other, and reports back. Agents that perform get **promoted**. Agents that
don't get **fired** — and their replacements are **bred from the genomes of the
best performers**, generation after generation.

The organism part isn't a metaphor bolted on top. It has a **heartbeat** (turns
per minute), a **metabolism** (tokens burned), **vital signs** you can read at a
glance, an **economy** where tokens are food and lazy agents starve, and a
**lineage** you can trace back to generation zero. Everything lives in one local
SQLite file — kill the process, restart it, and every agent picks up exactly
where it left off.

## See it alive in 20 seconds

No API key needed. One command fast-forwards a thriving, already-evolved
organism; the next opens the dashboard:

```bash
git clone https://github.com/AaryanBobde/ai-organism
cd ai-organism
python -m pip install -e ".[dev,dashboard]"

mkdir my-company
cd my-company
ai-organism demo   # populate a living, evolved company (offline)
ai-organism web    # open http://127.0.0.1:8765 — try Organism, Evolution & Lineage
```

## Build your own

```bash
mkdir my-company
cd my-company
ai-organism init   # config/ and data/
ai-organism seed   # hire a default 8-agent org
ai-organism web    # the dashboard's guided setup takes it from here
```

The setup guide walks you through connecting a brain: **Google Gemini** (a
[free key from Google AI Studio](https://aistudio.google.com/app/apikey) — no
credit card), Anthropic, OpenAI, DeepSeek, Kimi, GLM, Qwen, or any local
OpenAI-compatible server (LM Studio, vLLM, llama.cpp, Ollama). Keys go in your
OS keyring, never in config files.

**No API key, but a Claude or ChatGPT plan?** Sign in to the vendor's own
command-line tool once, then pick it in Settings or with one variable:

```bash
claude                                   # sign in, then exit
export AI_ORGANISM_BACKEND=claude-cli    # or: codex login, and codex-cli
```

The app runs that tool for you and never sees your login. This is for your own
use on your own computer; see
[Getting started](GETTING_STARTED.md#use-your-claude-or-chatgpt-account).

Then give it something to do — from the dashboard's chat, or the terminal:

```bash
ai-organism directive "Plan a Chrome extension that summarizes PDFs."
ai-organism run --turns 12
ai-organism vitals
```

## How work gets done

1. The CEO reads your request and gives it to the person who can do it. The
   whole company sees your original words, not a retelling.
2. An engineer writes the files, runs them, fixes what breaks, and hands them
   over. **Code that was not run since its last change cannot be handed over.**
3. Whoever asked opens the actual files, and accepts them or sends them back
   with a reason.
4. The CEO tells you what was made and what was not tested. Files are in
   `data/deliverables/`.

An agent that is stuck says so once and waits, instead of spending your tokens.

> **Agents run code on your computer.** Python, pytest and Node run without
> asking so that agents can test their work; everything else waits for your
> approval. This is not a sandbox. Use a container or a separate user account if
> that matters to you, or set `shell_auto_approve: []` to approve every command.

## What makes it an organism

- **♥ Vital signs.** One composite vitality score over pulse, metabolism,
  stress, and evolution — `dormant → thriving → feverish`, readable like a
  patient chart. (`ai-organism vitals`)
- **🧬 Evolution.** Fired roles are refilled by breeding new genomes —
  crossover and mutation over principles, heuristics, and hard-won
  anti-patterns of the fittest agents. Mutation adapts: it explores harder
  when a gene pool converges. (`ai-organism evolution-curve`)
- **🌱 A real ecosystem.** The token budget is carrying capacity. Mortality is
  density-dependent, roles grow or retire as their niches boom or collapse,
  and an extinction floor keeps a bad week from wiping the company.
  (`ai-organism population`)
- **🍖 An economy.** Turns burn energy, task bounties move it, and only your
  directives mint new money. Agents deep in debt starve — into the firing
  queue. Off by default. (`ai-organism economy`)
- **💤 Sleep and dreams.** Idle agents consolidate episodic memory into
  durable lessons they carry into every future turn. (`ai-organism sleep`)
- **🧠 Brains match rank.** Model tiers give the CEO a frontier model and the
  interns a cheap local one — a promotion literally upgrades an agent's
  brain, at a metabolic price it must earn back. (`ai-organism tiers`)
- **🏡 A real habitat.** Connect a GitHub repo and agents clone it, branch,
  commit under their own names, and open PRs — with pushes gated behind your
  approval, CI verdicts live on the dashboard, green PRs mergeable
  automatically, and red PRs repaired within a bounded budget.
  (`ai-organism habitat status`)
- **📈 It reports to you.** Once a day the CEO sends a briefing — what
  shipped, org changes, what's blocked on you — and your reply becomes its
  marching orders. (`ai-organism briefing`)

Under the hood it's deliberately boring: one scheduler, one LLM call at a time,
every message and decision written to SQLite with a hash-chained audit log.
`ai-organism maintain` runs the whole overnight loop — ingest GitHub issues,
work the budget, brief you — in one command. Run `ai-organism --help` for the
full command set, or `ai-organism replay --from-turn 1` to watch any company's
life story again.

## Host it for others

`ai-organism playground` turns a $5 VPS into a public, multi-tenant demo:
visitors found their own company in the browser, bring their own API key, and
can create an account to keep it. Shell and web tools are hard-disabled per
tenant. See the [hosting guide](docs/HOSTING.md).

## Learn more

- **[Getting started](GETTING_STARTED.md)** — a friendly walkthrough
- **[User guide](docs/USER_GUIDE.md)** — running a company as the Founder
- **[Architecture guide](docs/GUIDE.md)** — how it all works inside
- **[Security policy](SECURITY.md)** — threat model and hardening checklist

## Requirements

- **Python 3.11+**
- An LLM: a hosted API key (free Gemini keys work) or a local server

## Contributing

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).
Commits must be signed off (DCO): `git commit -s`.

## License

Apache-2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).

Copyright © 2024–2026 Aaryan Bobde and the AI Organism contributors.
The "AI Organism" name and branding are trademarks of Aaryan Bobde
and are not covered by the Apache-2.0 license.

Contact (including commercial inquiries): **theaiorganism@gmail.com**

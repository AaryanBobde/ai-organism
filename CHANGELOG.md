# Changelog

## 1.3.0 — Agents that finish the job

A real model was asked for a small command-line tool with tests. On 1.2.0 it
used 14 turns and delivered no files. The same model on this version delivered
working, tested files in 3 turns. Each change below comes from watching such runs.

**Work no longer gets lost or damaged**

* **Code arrived broken.** The tool-call reader stripped unescaped quotes, so
  `if __name__ == "__main__"` was saved as `== __main__` and reported as written.
  Calls now use `<arg>` blocks with literal values. The old one-line form still
  works when it can be read exactly, and is refused when it cannot.
* **Calls vanished.** Calls cut off by the length limit or placed in a code
  fence were dropped without a word. The agent is now told.
* **Agents saw 500 characters of any result.** Now 12,000
  (`tool_output_max_chars`), with a note when something is left out. `fs.read`
  pages through long files; `fs.edit` and `fs.append` are new.
* **Replies were cut at 2,000 tokens.** Now 8,000 with a task, 4,000 without.

**"Done" means something**

* Delivered code must have been run since its last change (`run_before_done`).
* `tests.run` runs the tests. It used to count test files and answer "ok".
* `lit.search` returns real works from Crossref. It used to invent references.
* Closing a task tells whoever asked for it. `task.show` opens the delivered
  files and `task.reopen` sends them back.
* A task with subtasks is finished by its owner. It used to close itself with the
  last subtask, without its own checks, and any agent could add that subtask.
* New companies require evidence, and judge nobody on one signal or on fewer
  than three finished tasks.

**The company works like one**

* Every role has a brief that says what it does and does not do
  (`agent/briefs.py`, or `brief:` in the role yaml). The prompt used to give a
  title and a threat of being fired.
* Managers see who can write files and run code, and give work to that person
  directly. Everyone sees the Founder's own words.
* Agents follow their managers. The prompt used to tell them not to.
* Tools that cannot work in the current setup are not offered.
* A stuck agent is set aside after `stall_turns` turns and whoever asked is told.
  It used to be scheduled until the token budget was gone. Waiting for an
  approval or for subtasks no longer costs turns either, and two agents can no
  longer keep each other busy with messages.
* `ai-organism run` prints what agents told you.

**Running code**

* Python, pytest and Node run without asking (`shell_auto_approve`), so agents
  can test their work. Everything else waits for approval. That now includes the
  `verify_cmd` an agent writes, which used to run `make`, `npm`, `go` and `cargo`
  unattended. Read the note in SECURITY.md.
* A partner company's message is no longer presented as the Founder's.

**Security: if you host a playground, upgrade**

* Visitors could run code on the host, although code is switched off for them:
  through `verify_cmd`, and through git settings written into the workspace.
* The host's `GITHUB_TOKEN` and model API keys could be sent to an address the
  visitor chose, and files could be published into folders on the host.
* The switch is now checked in one place (`config.may_run_code`), does not depend
  on a file that the dashboard rewrites, and is off whenever there is doubt.

**Models**

* Use a Claude or ChatGPT plan through the `claude` and `codex` commands
  (`claude-cli`, `codex-cli`).
* The Anthropic provider failed on its own default model, which rejects a custom
  `temperature`. OpenAI's reasoning models had a similar problem.
* `AI_ORGANISM_LOCAL_BASE_URL`, `AI_ORGANISM_LOCAL_MODEL`, `OPENAI_MODEL`,
  `OPENAI_BASE_URL` and the Ollama variables were documented but ignored by `run`.
  They apply when no provider is saved in Settings.

**Upgrading an existing company**

* Your `company.yaml` and role files are not changed. New settings use their
  defaults: agents may run Python, pytest and Node without asking, and must run
  code before delivering it.
* `organism_enabled`, `evidence_required` and the judging rules above are only
  set for new companies. Copy them from a fresh `ai-organism init` if you want them.
* To let existing engineers use `tests.run`, add `"tests.*"` to their role files.
* If agents verify work with `npm test`, `make` or similar, add those programs to
  `shell_auto_approve`. The Founder's own `verify_cmd` is not affected.

## Unreleased — First-run reliability: the newcomer path actually works

Driven by a real end-to-end run with a live free-tier Gemini key and a real
GitHub repository. Every fix below was reproduced live first.

* **Setup is now 3 steps, not 5, and Gemini-first.** `/welcome` slimmed to
  Brain → Habitat → Launch with a fraction of the copy. Step 1 is one
  field: paste a free Google AI Studio key (provider/model default to
  Gemini; every other provider is one link away in Settings). Step 3 folds
  identity + first directive + start into a single "Launch the company"
  action.
* **Gemini connection tests failed with a valid key.** Two causes, both
  fixed: the default model (`gemini-2.0-flash`) no longer has free-tier
  quota, so every blank-model test 429'd — defaults now track a current
  free-tier model; and connectivity probes used `max_tokens=16`,
  which a thinking model spends entirely on reasoning — now 256.
* **The Gemini default is a stable model, not a preview.** Preview models
  (`gemini-3-flash-preview`) get ~20 free requests per *day* — a
  multi-agent org burns that in minutes and then every turn 429s. The
  default is now `gemini-2.5-flash` (hundreds of free requests/day);
  `gemini-2.5-flash-lite` left the suggestions (retired for new users).
* **Model tiers without an explicit `model:` ignored the saved model.**
  They resolved to the shipped provider default instead of the model chosen
  in Settings, so picking a working model changed nothing while tiers were
  configured — and when the shipped default lost its free-tier quota, every
  turn 429'd with no visible cause. Model-less tiers now inherit the saved
  Settings model.
* **Rate-limit retries now wait as long as the provider asks.** Gemini's
  compat endpoint sends no `Retry-After` header — the wait time only
  appears in the JSON error body ("Please retry in 37s."). The retry
  helper's 0.5s/1s backoff never outlasted a per-minute quota window, so
  one 429 killed a whole multi-step agent turn and its work. 429 bodies
  are now parsed for the suggested delay (capped at 65s).
  New `tests/test_llm_retry.py`.
* **The overview now says loudly when no work is getting done.** A worker
  can be "running" while every turn silently fails (exhausted quota,
  retired model, revoked key) — the dashboard looked busy and said
  nothing. Two or more consecutive failed turns now raise a prominent
  banner on the Overview with a plain-language cause (Gemini quota 429s,
  auth failures and dead models get specific advice), the raw error behind
  a disclosure, and a link to Settings. The Scheduler panel stops claiming
  "agents are working" while the streak lasts. New `tests/test_turn_health.py`.
* **Thinking models stalled the whole org.** Gemini 3 reasons inside
  `max_tokens`; the 800-token regular-turn cap left the CEO a truncated,
  tool-call-free reply and the delegation cascade died on turn one. Regular
  turns now get 2000 tokens, and the Gemini compat backend requests
  `reasoning_effort: "low"` (faster, cheaper, leaves room for the answer).
* **No more double success+error messages.** Wizard "connected ✓ /
  Continue" affordances are suppressed while an error banner is showing.
* **"No active agents" on the first directive is gone.** A company straight
  from `ai-organism init` has no staff; `/welcome/launch` and
  `/control/directive` now auto-hire the default org before delivering.
* **Stale role files from old releases silently broke the habitat.**
  Companies created before the habitat era have role yamls without
  `repo.*`/`fs.*`/`web.*` grants, so agents hit "permission denied" with no
  cause visible. Enabling the habitat now merges missing default tool
  grants into unmodified default role files (`sync_default_role_tools`);
  custom roles are never touched.
* **Habitat "Test connection" reported false positives.** It read the
  repo's `permissions` field — which reflects the *user's* rights, not the
  token's grants — so a fine-grained token without the Contents permission
  showed "✓ can push" while every git clone/push failed. Both the Settings
  test and the wizard now probe `/contents/` directly and say exactly which
  permission is missing.
* **Answering an escalation now wakes the worker.** The Founder's reply is
  precisely what the blocked agent is waiting on; under idle-skip nothing
  else would ever schedule it.
* **Role-permission denials explain themselves.** The bare "permission
  denied" an agent got when its role lacked a tool grant read exactly like
  an external auth failure — CEOs concluded GitHub was broken and escalated
  in a loop. The denial now names the role, the tool, and says to delegate.
* **Gemini's `<tool_code>` spelling now works.** Gemini models emit
  `<tool_code>` no matter what the prompt says; those calls were silently
  dropped — the agent believed it had acted while nothing ran — and the raw
  block leaked into dashboard turn summaries. Both spellings parse (pairs
  must match), and truncated trailing blocks are stripped from prose.
* **Multiline files no longer ship with literal `\n`.** The tool-call DSL
  is one shlex line, so agents can only write `text="line1\nline2"` — and
  that backslash-n reached a real PR verbatim. `fs.write` unescapes when
  the text has escape sequences but no real newlines.
* **Stale approval requests stop cluttering the queue.** A new request for
  the same tool with different args supersedes the agent's older pending
  ones (a real run left 4 pendings for one job); `approve`/`deny` work as
  decision aliases; superseded rows render neutrally.
* **Approval notices no longer masquerade as open escalations.** They are
  decided on /approvals (its badge already counts them); the escalations
  badge and page now count only genuine questions — dozens of phantom
  "open escalations" that were already settled are gone.
* **Git credential helpers can't pollute the habitat.** Git Credential
  Manager writes `system-commandline-sentinel-files/` into HOME on every
  run, and HOME pointed inside the clone — one `git add -A` from shipping
  junk in a PR. HOME now stays out of working copies and clones get a
  local ignore rule (healed on re-sync for existing clones).
* **Interrupted clones no longer poison the habitat.** A clone killed
  mid-checkout left `.git` intact and the files gone — and because sync
  only fetches once `.git` exists, every later sync reported "up to date"
  on a husk. Agents escalated "the repo only contains .git" in circles
  (one invented a `fix-checkout-hard` branch to dig itself out). A failed
  clone now removes the partial directory it created, and sync restores a
  working tree whose tracked files are massively missing (untracked work
  is never touched).
* **Every dashboard page has a render smoke test** (`tests/test_pages_smoke.py`).
* **The organism metaphor now explains itself in the UI.** Every opaque
  term — vitality, pulse, metabolism, evolution depth, cells/organs, stress
  load, fitness, generations — carries a hover/focus tooltip in plain
  words, every rail destination says what lives behind it, and the stat
  cards, provider and scheduler panels explain what they measure. New
  `.tip` component in `base.html`; `tests/test_ui_explainers.py`.

## Unreleased — Guided onboarding + the mock backend is gone

Product-readiness batch: a first-run experience that gets a new Founder from
signup to a working company, and no more confusing offline pseudo-provider.
New cases in `tests/test_onboarding.py`; suite at 526.

* **`/welcome` guided setup.** A brand-new company (nothing configured, no
  history) now lands in a skippable five-step wizard styled to the Field
  Station design: **Identity** (name + mission) → **Brain** (connect a
  provider; the recommended path walks through creating a **free Google AI
  Studio key** — no credit card — with every other provider one dropdown
  away) → **Habitat** (fine-grained GitHub token walkthrough with safe
  defaults: approval-gated pushes, no auto-merge) → **Directive** (example
  chips; sending one starts the scheduler) → **Liftoff** (setup checklist +
  tour cards). Each save flows through the same code paths as Settings and
  the Brain step live-tests the key before continuing. State lives in one
  `runtime_state` key (`onboarding`); the rail shows a "Setup guide" entry
  until a provider is saved; spectators and the showcase tour can never
  reach `/welcome` (same rule as `/settings`).
* **The mock backend is fully removed from the product.** It confused real
  users ("why does my company produce placeholders?"). The provider
  registry, Settings dropdown, config defaults (`default_backend` is now
  empty), CLI, playground and all docs no longer know it. In its place is
  an honest **unconfigured** state: `resolve_backend` returns an
  `UNCONFIGURED` sentinel, the gateway builds a backend whose every call
  fails with "No AI provider is configured — open /welcome or Settings",
  the Overview/Settings render a setup prompt, and playground tenants start
  unconfigured (each founder connects their own key). The showcase tour's
  fabricated turns are labeled `demo`, not `mock`.
* **Test suite keeps its deterministic backend — privately.** The old
  `ai_organism/llm/mock.py` moved to `tests/mock_llm.py`;
  `tests/conftest.py` registers it via two new public extension hooks,
  `providers.register_provider()` and `gateway.register_backend_kind()`,
  so `provider="mock"` stays valid in-process for tests while a clean
  interpreter ships zero mock surface (asserted by a subprocess test).

## Unreleased — Full-app audit: five hardening fixes

From a whole-codebase review. Tests in `tests/test_audit_fixes_2026_07.py`
(22) plus a new `tests/conftest.py` guard; suite at 511.

* **Cross-origin write protection (API-key exfiltration fix).** The
  dashboard usually runs with no auth on localhost and every control is a
  plain form POST, so any web page the Founder visited could POST
  `/control/llm` with an attacker's `base_url` — and the gateway's live
  reload would then send the *saved API key* to that server on the next
  turn. A same-origin middleware (`install_same_origin_guard`) now rejects
  state-changing requests whose `Origin` doesn't match the `Host` (and the
  opaque `null` origin), on both the tenant dashboard and the playground
  landing app. Non-browser clients (curl, the CLI, federation peers) send
  no `Origin` and pass; `/api/v1/federation/*` is exempt (peers self-auth).
* **Approvals now reach the agent.** Deciding a parked tool call
  (dashboard or CLI) sends the agent a `system` message. Without it, an
  agent with no other work was never rescheduled under idle-skip
  (`schedule_idle_agents=False`, the default), so an approved push sat
  unexecuted forever; and an approval only matches a re-issue whose args
  hash identically, so the message quotes the exact canonical args to
  re-send (approved) or explains the refusal (denied).
* **Habitat token status was misread.** `/habitat` checked only the
  `token_env` variable while the org actually resolves a token saved in its
  own DB (Settings → GitHub Habitat) — so a Founder who saved a token there
  saw a false "token ✗" while pushes authenticated fine. The page now
  reports either source and never passes the secret into a template (the
  PRs/issues partials pop it too).
* **Orphaned background jobs are swept.** A job claimed by a worker that
  then crashed stayed `running` forever (the agent's `jobs.poll` polled it
  indefinitely). Schema **v20** adds `jobs.pid`, recorded at claim;
  `JobsRegistry.sweep_orphaned()` (run at scheduler startup, mirroring the
  turn-crash sweep) fails jobs whose claimant is gone, sparing those held
  by a live peer.
* **No XSS from provider model lists.** Settings built model `<option>`s
  with `innerHTML` and `${…}` interpolation; a model id from a
  Founder-settable `base_url`'s `/models` response is untrusted and could
  carry markup. All option/ladder/legend building now uses DOM APIs.

Also: a `tests/conftest.py` autouse guard intercepts the one detached
`ai-organism run` worker spawn so no test forks a real background process
(the suite used to leak orphaned workers); all other subprocesses pass
through untouched.

## Unreleased — The dashboard configures everything (no yaml required)

Nothing a Founder needs is hidden in config files anymore. New cases in
`tests/test_dashboard_ux.py`:

* **Budgets & Economy in Settings** — the daily token budget (the
  ecosystem's carrying capacity) and the $/1k-token price (what makes the
  Economy page speak in real money) are now dashboard fields
  (`/control/budgets`), validated and audited as `config.budgets`.
* **Publishing in Settings** — a row-based editor for `publish_targets`
  (`/control/publish`): folders and https-only webhooks, with an explicit
  trusted/untrusted choice per webhook. Advanced yaml-only keys
  (`token_env`, `max_inline_bytes`) survive UI saves but are deliberately
  not editable from the form — on a shared host, letting a visitor name a
  server env var would leak it to a webhook they control.
* **↻ refresh list no longer surfaces raw 401s** — with no API key it now
  answers "paste your API key first" (without a wasted network call) and
  still fills the datalist with the provider's known models; a rejected key
  or unreachable base URL comes back as one human sentence.
* **No more "edit company.yaml"** — every dashboard callout that used to
  point at the config file (Economy price, Ecosystem budget, Habitat setup,
  publish targets, auto-merge) now deep-links to the matching Settings
  section, and Settings grew a section jump-bar
  (Company · Provider · Habitat · Tiers · Budgets · Publishing).

## Unreleased — Public hosting, the shell kill-switch, and Model Tiers in the UI

Everything needed to put a playground on your own domain safely, and to
configure per-rank brains without touching yaml. Covered by new cases in
`tests/test_security_hardening.py`, `tests/test_playground.py`,
`tests/test_llm_settings.py` and `tests/test_dashboard_ux.py`:

* **`shell_tools_enabled` kill-switch** — a company-wide master switch for
  `shell.exec` (all modes, foreground and background jobs), mirroring
  `web_tools_enabled`. Role grants and HITL approval still apply when on.
  The playground sets it `false` on every tenant: the visitor *is* their
  tenant's Founder, so Founder-approval is not a boundary on a shared host —
  without this, a visitor could approve their own agents' shell commands and
  run code on the operator's machine (and read other tenants' data).
* **Model Tiers in the dashboard** (Settings → Model Tiers) — configure
  per-rank brains visually: tier rows (name, provider, model, up-to-rank,
  energy multiplier, per-provider API key, base URL for local servers), a
  live rank ladder that shows which of ranks 1–10 thinks on which tier as
  you type, per-provider key status (saved / env / default / needed), and a
  one-click three-tier example. Saving validates and writes `model_tiers`
  into company.yaml (applied on the next worker start) and audits as
  `llm.tiers.updated`. Because every playground tenant has its own config
  and DB, visitors get per-user tiers for free.
* **Per-provider API keys** (`llm_provider_keys`, migration v19) — the
  Settings row still holds the default backend's key, but tiers can span
  providers; each extra provider's key now has a home (keyring-backed when
  available, else the gitignored data/ DB). Tier key resolution becomes:
  saved default key (same provider) → per-provider store → provider env var.
* **Playground deployment paved-path** — `docker-compose.playground.yml` +
  `Caddyfile.playground` (auto-TLS via `PLAYGROUND_DOMAIN`, no basic auth —
  the /join capability URL is the access model, `/metrics` refused) and
  `docs/HOSTING.md`, a guide covering both the public playground and the
  private single-company stack: DNS, .env, guardrails, sizing, and the
  things not to do.
* **📌 Keep — persistent playground companies** — companies still dissolve
  after the TTL, but the landing page now has a Keep button (per company)
  that exempts it from the sweep until released; the landing page counts
  kept companies and tells visitors to bookmark their `/join` link. The
  sweep also retries once behind `gc.collect()` — on Windows a SQLite
  handle trapped in a garbage cycle used to keep expired tenant folders
  undeletable.
* **Per-company GitHub credentials + Habitat in the UI** — a GitHub token
  saved from the dashboard now lives in that company's own database
  (keyring-backed, `llm_provider_keys` row `github`) and beats
  `habitat.token_env`; every tenant on a shared host connects its *own*
  GitHub. New Settings sections: **Company** (name, mission) and **GitHub
  Habitat** (repository, owner/repo, token, branches, push/auto-merge
  policy, repair budget) with a live *Test connection* check against the
  GitHub API (`/control/company`, `/control/habitat`,
  `/control/habitat/test`; audited as `habitat.settings.updated`).
  `habitat status` reports where the token comes from. The Docker image
  now installs git, so container deployments can actually run the habitat
  loop.
* **Playground accounts** (`ai_organism/web/accounts.py`, covered by
  `tests/test_playground_accounts.py`) — email + password sign-in on the
  landing page. A company created or 📌 kept while signed in is *owned*:
  the dispatcher opens it only for a browser signed in as its owner
  (checked on every request — a leaked `/join` link no longer admits
  strangers), and signing in from any other browser lists the owner's
  companies again with keys, tiers and habitat exactly as configured.
  Keeping now *requires* an account, since kept companies hold real
  secrets. Passwords are scrypt-hashed (PBKDF2 fallback), sessions are
  opaque 256-bit tokens stored as SHA-256 in `accounts.sqlite` with a
  30-day TTL, and five failed logins throttle the email for a minute.
  Anonymous companies keep the old capability-link model and TTL.
* **The tour** — `/playground/tour` opens a seeded, read-only showcase
  company (built with `demo.build_demo`: five generations of genuine
  lineage, rising fitness, shipped work, a live vitality trace) so the
  first thing a visitor sees is a thriving organism, not a blank canvas
  on the mock backend. It refreshes its history hourly, never expires,
  never counts against the tenant cap, and refuses every mutating route.
* **👀 Spectator links** — each company row's share button copies a
  `/watch/<tid>/<token>` link granting read-only viewing: GET-only,
  Settings off-limits, enforced by the dispatcher regardless of cookies.
  Full access to unowned companies now requires the join capability, so
  a spectator can never escalate.
* **First-hour experience** — the Chat page offers one-click starter
  directives ("Launch plan", "First sprint", …) that prefill the box,
  and sending any chat message or directive now auto-starts the worker
  (audited as `worker.started` with its trigger) — no hunting for the
  Start button to get a first reply.
* **Per-IP throttles** — company creation (3/hour/IP) and signup
  (5/hour/IP), `X-Forwarded-For`-aware, so a script can't fill the
  tenant cap or mass-register accounts.

## The merge pipeline, publishing habitats, and the Habitat & Economy views

The organism's outward loop now closes without a human code review, and the
Founder can finally *watch* it act. Covered by `tests/test_merge_publish.py`:

* **Merge pipeline** — `pr.status` reads a PR's CI verdict (check-runs +
  legacy commit statuses combined); `pr.merge` lands a work-branch PR on the
  default branch when — and only when — `habitat.allow_merge: true` is set
  and every check is green (`merge_require_checks: false` waives CI;
  `merge_method:` picks merge/squash/rebase). Only `branch_prefix` branches
  targeting the default branch qualify, drafts are refused, and every merge
  is audited as `habitat.pr.merged`. `ai-organism habitat prs` lists open
  PRs with CI verdicts; `--merge-green` sweeps the queue. The pipeline is:
  `maintain` opens PRs → CI reviews → `habitat prs --merge-green` lands them.
* **Publishing habitats** — `publish_targets:` in company.yaml declares
  folders and webhooks finished work may ship to; agents call
  `task.publish task=<id> target=<name>` to send a done task's *frozen*
  deliverables there (never live workspace files). Folder targets copy under
  the configured path; webhook targets POST JSON (inline text for small
  textual files) and are refused unless the target carries `trusted: true` —
  the destination set is fixed in config, so a prompt-injected agent cannot
  invent URLs. Audited as `deliverable.published`; Founder-side:
  `ai-organism publish <task> <target>`.
* **Habitat dashboard view** (`/habitat`) — the repo card (push/merge/token
  state), open PRs with live CI verdicts, open issues, each agent's working
  copy (branch + dirty files), publish targets, and the full outward-activity
  feed (pushes, PRs, merges, publishes) from the audit chain. GitHub calls
  load lazily so the page renders instantly offline.
* **Economy dashboard view** (`/economy`, `GET /api/v1/economy`) — cost vs.
  value: tokens burned (lifetime/today), tasks done and machine-verified,
  tokens per finished task, and per-agent burn/turns/done/energy. Set
  `price_per_1k_tokens:` and everything is also priced in dollars, including
  $ per finished task.
* Habitat/publish events now stream to the dashboard as lifecycle toasts
  ("PR #7 passed its checks and was merged").
* **PR round-trip, with a loop breaker** — a red PR heals itself instead of
  waiting: `maintain` (and `habitat prs --fix-red`) turns each open
  work-branch PR whose CI is *failing* into one bounded repair task, and the
  new `pr.feedback` tool gives the owner the failing-check output plus
  review comments in a single capped, `<untrusted>`-enveloped read; fixes
  are pushed to the same branch so the PR updates in place. Token discipline
  is structural, not hopeful: at most `habitat.max_fix_attempts` (default 2)
  repair tasks are EVER created per PR — after that the PR waits for the
  Founder (the dashboard shows "needs you") — no new attempt spawns while
  one is open, green/pending PRs trigger nothing, and feedback bodies are
  truncated at the source (1.2k/item, 8k/read). `max_fix_attempts: 0`
  disables the round-trip entirely.

## Deep work, verify-first culture, and `ai-organism maintain`

Three fixes aimed at the same question: does the org actually produce real,
checkable work per token? Covered by `tests/test_deep_work.py`,
`tests/test_maintain.py`, and new cases in `tests/test_vitals.py`:

* **Deep-work turns** — a normal turn stays a small loop (`max_steps`
  rounds, ~800 tokens each), but an agent that *owns* an open or
  in-progress task now gets a deep-work session: up to
  `deep_work_max_steps` (default 16) tool rounds at
  `deep_work_max_tokens` (default 2000) per round, plus a `# Deep work`
  prompt block naming its live tasks and telling it to finish work
  end-to-end (edit → run → verify → close with evidence) instead of
  shipping one thin slice per turn. The loop still ends the moment the
  agent stops emitting tool calls, so cost scales with work actually
  done. `deep_work_enabled: false` restores the old behavior.
* **Verify-first culture** — when `auto_verify_enabled` is on, every
  agent's prompt carries a `# Verification culture` block: tasks whose
  outcome a command can check should be created with `verify_cmd=...`,
  and closes should attach `artifacts=...`. And the organism now *reads
  its own honesty*: vitals gained **verification** — the % of done tasks
  a machine verifier confirmed (`verified_done` alongside) — shown in
  `ai-organism vitals`, and in `GET /api/v1/vitals`. This is the quality
  of the fitness signal all selection and breeding depends on.
* **`ai-organism maintain`** — the overnight loop as one command:
  requires a habitat, ingests the repo's open GitHub issues as tasks
  (idempotent; git-only habitats skip ingest with a note), runs the
  normal scheduler loop within the token budget, prints a session
  summary (turns, tasks done + machine-verified, deliverables,
  pushes/PRs, approvals waiting on you), and closes by force-composing
  the Founder briefing. Wake up, read the briefing, approve the PRs.
  `--turns/--issues/--owner/--no-brief` to taste. (The `run` loop was
  extracted into shared helpers — `_build_run_scheduler` /
  `_drive_scheduler` — so `run` and `maintain` drive identical machinery.)

## Unreleased — The daily Founder briefing (two-way)

The company now reports to you — and you steer it by replying. Covered by
`tests/test_briefing.py`:

* **The morning report** — once per `briefing_interval_hours` (default
  daily, and only when at least `briefing_min_turns` happened), the CEO
  composes a markdown briefing from a structured fact sheet: what shipped
  (done tasks, machine-verified count, deliverables, habitat pushes/PRs),
  org changes (births, deaths, promotions, dreams), health (vitality,
  stress, budget, starving agents), and — the important part — **Needs
  your decision**: every pending tool approval (with its
  `ai-organism approval approve <id>` handle) and every unanswered
  escalation. Stored in `briefings` (schema v18) and echoed to the
  lifecycle feed (📰).
* **Two-way by construction** — the briefing is delivered as a *chat
  message from the CEO to the Founder*, so it lands in the dashboard Chat
  (and toasts over SSE). Reply there — or with
  `ai-organism briefing --reply "..."` — and the existing founder-chat
  guidance makes the CEO answer and act on your reply on its next turn.
* **Never miss a day** — one small LLM pass writes the narrative (the
  prompt pins the fact sheet as data-not-instructions; `briefing_tier` can
  route it to a cheap model tier); if the backend is unreachable, a
  deterministic rendering of the same facts is delivered instead. The
  offline mock backend answers briefing prompts with a deterministic
  report, so the whole loop works without an API key.
* **Fires on its own** — the scheduler checks the throttle after each turn
  (a busy org still reports) and in the idle path (a quiet org reports
  too, after dreaming). `ai-organism briefing` reads the latest or
  composes a fresh one with `--force`.

## Unreleased — The habitat (a real repository to live in)

The organism can now maintain real software. Point `habitat.remote` in
company.yaml at a git URL (or local path) and agents gain the actual
engineering loop. Covered by `tests/test_habitat.py`:

* **Per-agent working copies** — `repo.sync` clones the habitat into the
  agent's own sandboxed workspace (the same isolation `fs.*` and the task
  verifier already run in), so agents edit repo files with the tools they
  already have and `verify_cmd` can run the repo's real test suite.
* **The delivery loop** — `repo.branch` (work branches are forced under
  `habitat.branch_prefix`), `repo.status` / `repo.diff` / `repo.log`
  (upstream text is defanged), `repo.commit` (attributed to the agent,
  refused on the default branch), then **`repo.push` and `pr.open` — both
  Founder-approved** via the existing HITL gate, like `shell.exec`. Pushes
  never touch the default branch and never force. `pr.open ... task=<id>`
  records the PR URL as the task's evidence — verified outcomes now point
  at real pull requests.
* **Issues are food** — `habitat.issues` lists the repo's open GitHub
  issues (wrapped in the `<untrusted>` envelope — issue text is written by
  strangers), and `ai-organism habitat issues --as-tasks` ingests them as
  tasks, idempotently. `ai-organism habitat status` shows the config plus
  every agent's working copy and branch.
* **Token hygiene** — the GitHub token is read from `habitat.token_env` at
  call time, spliced into the push URL in memory only, and redacted from
  all output and audit. Git runs argv-only with prompts disabled
  (`GIT_TERMINAL_PROMPT=0`), under the sandbox env whitelist. A local-path
  remote runs the whole git loop offline — no GitHub, no token (that's how
  the tests run, against a local bare repo).
* The software pack's offline `repo.commit` simulation promised that "a
  production pack can swap in live implementations without changing how
  agents call them" — this is that swap: with a habitat configured the
  real git tool serves the call; without one it delegates back to the
  pack's journal, so pack-only companies are unchanged.

## Unreleased — Sleep & dreams (memory consolidation)

Agents no longer have to die for their lessons to persist. Covered by
`tests/test_sleep.py`:

* **Dreaming** — when the scheduler runs out of work, an idle organism now
  *sleeps*: one agent per idle pass gets a small memory-consolidation LLM
  call that replays its recent episodic memory (thoughts, tool outputs,
  messages) and distills up to `sleep_max_lessons` durable lessons, which
  are appended to its **core memory** — the file loaded into every future
  prompt. The organism literally gets wiser in its sleep. Dreams appear in
  the lifecycle feed (💤 "Ada slept and kept 2 lessons") and are recorded
  in `sleep_log` (schema v17) plus the audit chain.
* **Bounded cost** — a per-agent interval throttle
  (`sleep_interval_minutes`, default 6h), a minimum of
  `sleep_min_new_entries` new episodic entries since the last dream, and a
  small max_tokens on the dream call. `sleep_tier` can pin dreaming to a
  cheap model tier so consolidation never burns frontier tokens. A failed
  dream costs nothing and is never fatal. `sleep_enabled: false` makes
  idle strictly free.
* **Safety** — episodic entries can carry untrusted text (web fetches,
  peer messages): the dream prompt pins them as data-not-instructions,
  only `LESSON:` lines are parsed, and lessons are defanged and
  length-capped before touching core memory.
* **CLI** — `ai-organism sleep [--agent X] [--force]` runs a consolidation
  pass on demand and prints the lessons each agent kept. The offline mock
  backend answers dream prompts with deterministic lessons, so the whole
  loop works without an API key.

## Unreleased — The energy economy (metabolism with consequences)

Tokens are now currency. Covered by `tests/test_economy.py`:

* **Energy ledger** (`energy_ledger`, schema v16) — every agent carries a
  balance: seeded on first sight (`economy.seed_energy`), **debited every
  turn** by tokens × its model tier's cost multiplier (a frontier brain
  eats 12× per token what a local one does), credited by bounties and
  Founder grants. Append-only and auditable.
* **Task bounties** — `task.create ... bounty=N`. An *agent* creator
  escrows the bounty from its own balance (clamped to what it holds —
  no promising energy you don't have), so internal bounty-farming is
  zero-sum; **the Founder mints** — founder bounties are the organism's
  energy inflow, the way sunlight enters a food chain. Closing `done`
  pays the owner (rollup-closed parents settle too); `abandoned` refunds
  the escrow. Agents see their balance and the rules in-prompt (`# Energy`).
* **Starvation is selection** — at each period close, agents whose balance
  sits below `economy.starvation_threshold` join the promotion engine's
  fire candidates (no second strike needed — debt is already cumulative),
  filtered through the same population dynamics as every other death, so
  a lean stretch thins the herd without wiping the company.
* **CLI** — `ai-organism economy` (balances, earned/burned, fed → hungry →
  starving states) and `ai-organism economy grant <agent> <amount>`.
  Opt-in via `economy.enabled: true` (it adds selection pressure).
* Fixed a latent upgrade bug this work exposed: **schema migrations now
  auto-apply when an existing company is loaded** (CLI and dashboard), not
  only at `ai-organism init` — previously a company created by an older
  version crashed on features that query post-upgrade tables.

## Unreleased — Model tiers (brain size vs. energy)

Different ranks can now think on different models. Covered by
`tests/test_model_tiers.py`:

* **`model_tiers:` in company.yaml** — a list of named tiers, each binding a
  rank band (`max_rank`) to a provider/model with a metabolic
  `cost_multiplier`. The CEO can run on a frontier model while interns run
  on a cheap local one — and because tiers key off rank, a **promotion
  literally upgrades an agent's brain** (and a demotion downgrades it).
  A role YAML can pin a tier by name via `model_tier:`. Empty list
  (default) = the single default backend, exactly as before.
* **Gateway routing** — each turn's LLM calls carry the agent's tier; the
  gateway lazily builds one backend per tier (key resolution matches the
  Settings page: saved dashboard key for the same provider, else the
  provider's env var) and falls back to the default backend — with an
  audit record — if a tier's backend can't be built. Saving new LLM
  settings clears the tier cache so keys refresh without a restart. All
  tiers still funnel through the same single-flight lock, global budget
  and circuit breaker.
* **Accounting** — every turn records which tier served it (`turns.tier`,
  schema v15). New CLI **`ai-organism tiers`** shows each tier's rank band,
  agents, raw tokens today and *energy* today (tokens × multiplier) — the
  cost basis the economy consumes.
* Agents are told their tier in-prompt (`# Cognition`) so an expensive
  brain knows to spend its tokens like it costs something.

## Unreleased — Playground mode (public multi-tenant demo)

`ai-organism playground` hosts a public demo where visitors found their own
AI Organism company from the browser — no CLI, no API key. Covered by
`tests/test_playground.py`:

* **Landing page** (`/playground`) — create a company (name + optional
  mission) and see the ones you've made. Each tenant is a complete,
  normal AI Organism root under `<root>/tenants/<tid>/` (every CLI command
  works against it too), seeded with the default org and pointed at the
  offline **mock** backend (`--backend` to change).
* **Zero-rewrite tenancy** — the tenant you're driving is selected by
  cookie, and every non-playground path is forwarded verbatim to that
  tenant's regular Founder dashboard. Absolute URLs, htmx polling and the
  SSE stream all work unmodified. `/join/<tid>` is an unguessable
  capability link: opening it switches you to (and lets you share) that
  company — the right access model for a playground, not an enterprise
  boundary. Don't set `AI_ORGANISM_DASHBOARD_TOKEN` on a playground
  deployment; it would lock visitors out (the CLI warns).
* **Guardrails per tenant** — a small daily token budget
  (`--token-budget`, default 25k) written into the tenant's company.yaml,
  `web_tools_enabled: false` (visitors' agents must not fetch the web from
  the operator's IP), a global tenant cap (`--max-tenants`, default 25),
  and a TTL sweep (`--ttl-hours`, default 24) that dissolves expired
  companies — asking a still-running worker to shut down first and only
  deleting once it has.

## Unreleased — Founder ⇄ CEO chat

You can now *talk* to your company instead of only commanding it. Covered
by `tests/test_chat.py`:

* **Chat view** (`/chat`) — a conversation thread between you and any
  active agent (defaults to the highest-ranked, i.e. the CEO). The thread
  interleaves chat both ways plus the directives and escalations you've
  exchanged with that agent, so the full Founder↔agent history reads as
  one conversation. New messages stream in live over the SSE channel — no
  reload — and incoming replies toast on every other page (💬). A callout
  warns when the scheduler isn't running (agents can only reply on a turn).
* **`founder.reply` tool** — the conversational agent→Founder channel.
  Unlike `founder.escalate` it carries no stress semantics (escalations
  feed the organism's stress vital; chat doesn't). Granted wherever
  `founder.escalate` is granted in fresh seeds and added to
  `tools_self_grantable`; existing companies add it to their role yamls.
* **Clarify before you decompose** — when an agent has unread Founder chat,
  its turn prompt now carries explicit guidance: reply this turn via
  `founder.reply`, and if the request is ambiguous ask ONE clarifying
  question *before* creating any tasks. New message kind `chat`.

## Unreleased — Live dashboard (SSE) & notifications

The dashboard now *streams*. Covered by `tests/test_sse.py`:

* **`GET /events`** — one server-sent-events connection per page carries
  typed events the moment they land in the database: `lifecycle` (births,
  deaths, breeding, promotions), `escalation`, `deliverable`, `approval`
  and `turn`. The worker is a separate process sharing SQLite, so the
  stream is a 2-second cursor poll server-side — clients still get
  near-instant push semantics over a single connection. Heartbeat comments
  keep proxies from timing the stream out; a transient DB error never
  kills the stream. `?cycles=N` bounds it for tests/curl.
* **Toast notifications on every page** — escalations (🚨, links to the
  reply form), shipped deliverables (📦, links to the artifact), approval
  requests (✋) and major life events (🐣 births / 🍂 firings / 🧬 evolution /
  ⬆️⬇️ promotions) slide in bottom-right, styled to the design system, and
  auto-dismiss. No new JS dependencies — a small vanilla `EventSource`
  client in the base template.
* **Instant panel refresh** — the Overview's vitals / status / life-events
  / activity panels now refresh the moment an SSE event arrives (throttled
  client-side), with the old fixed polling slowed to 30–45s as a fallback
  for browsers or proxies without SSE. EventSource reconnects on its own
  after drops.
* Deployment note: `EventSource` cannot send an `Authorization` header, so
  in token-auth deployments the stream authenticates like every other
  request — the reverse proxy injects the bearer (the shipped Caddyfile
  already does).

## Unreleased — Deliverables pipeline & Work board

The company's output is now visible. Covered by `tests/test_deliverables.py`:

* **Artifacts at closure** — `task.close` accepts
  `artifacts=<comma-separated workspace files>`. The named files are read
  from the **owner's** workspace (sandbox-validated: no absolute paths, no
  escapes), frozen into `data/deliverables/<task_id>/` and recorded in the
  new `artifacts` table (schema v14) — later workspace edits never change a
  shipped deliverable. A bad path, an over-cap file
  (`artifact_max_bytes`, default 2 MB) or too many files
  (`artifact_max_count`, default 10) refuses the whole close so the agent
  retries with the right paths. An attached artifact satisfies
  `evidence_required`, and when no evidence was passed the first artifact
  becomes the task's `evidence_uri`.
* **Work board** — new dashboard view `/tasks`: every task as a card in
  open / in-progress / done / abandoned columns, with owner, outcome score
  (✓ machine-verified vs ★ peer-evaluated), deliverable count and stat
  cards (incl. machine-verified and with-deliverables counts).
* **Task detail** — `/task/{id}`: description, creator/owner, verifier
  command, evidence, outcome score, subtasks, and the task's deliverables
  with per-file view/download plus a download-all
  `/api/v1/tasks/{id}/artifacts.zip`.
* **Deliverables gallery** — `/deliverables`: everything the company
  shipped, newest first — inline text preview at `/artifact/{id}`
  (binary types are download-only), raw download at
  `/artifact/{id}/download`. All new routes sit behind the same dashboard
  auth as the rest of the Founder console.
* **CLI** — `ai-organism deliverables [--task ID]` lists shipped files with
  their on-disk paths.
* Polish: `task.close` now rejects unknown statuses up front, and the
  top-nav wraps on narrow screens instead of overflowing.

## Unreleased — Real senses, real fitness (web tools + auto-verified outcomes)

Two capability features that ground the evolutionary loop in objective
reality, covered by `tests/test_web_and_verify.py`:

* **Web research tools** — new `web.search` and `web.fetch` built-ins give
  agents read-only access to the public internet (search is DuckDuckGo HTML,
  no API key; a SearxNG-compatible `web_search_endpoint` can be configured
  instead). Safety model:
  - http/https only; optional hard `web_allowed_domains` allowlist;
  - SSRF guard: hosts must resolve to public addresses (loopback, RFC1918,
    link-local/cloud-metadata, CGN all refused), re-checked per redirect hop;
  - responses stream in and are capped at `web_fetch_max_bytes`;
  - fetched content is wrapped in an `<untrusted>` envelope with tool-call /
    envelope markup defanged, so a hostile page can neither execute tools
    nor escape the envelope. Config: `web_tools_enabled` (default true),
    role-gated by `"web.*"` in role yamls (granted to research, engineering,
    marketing and intern roles in fresh seeds — existing companies add the
    glob to their role yamls, or agents may self-grant `web.search`/
    `web.fetch` via `role.propose`).
* **Auto-verified outcomes** — tasks can carry a `verify_cmd`, authored by
  the task *creator* at `task.create`. Closing the task `done` runs the
  command in the owner's workspace (argv-only, no shell; whitelisted env;
  `verify_allowed_commands` program allowlist; `verify_timeout_seconds`):
  - pass → the close proceeds and the task is auto-evaluated
    (`evaluator='verifier:auto'`, evidence recorded), feeding the outcomes
    KPI at full weight — fitness grounded in "the check passed", not
    "another LLM said it was fine";
  - fail → the close is **refused** with the verifier output, so the owner
    iterates until the work actually works;
  - a passing verifier may print `VERIFY_SCORE: <0..1>` for partial credit
    (e.g. a test pass ratio);
  - anti-gaming: a self-authored check (creator == owner) still gates the
    close but earns **no** eval credit — the sibling-verification rule
    holds. A verifier also satisfies `evidence_required`.
  Schema v13 adds `tasks.verify_cmd`; kill switch `auto_verify_enabled`.

## Unreleased — Selection & scheduling correctness

Follow-up fixes from the senior-engineering review, covered by
`tests/test_review_findings.py`:

* **Founder directives jump the queue now.** Scheduler priority used raw
  idle *seconds* for staleness, which drowned every other term — an agent
  idle a few minutes longer always beat one holding a fresh directive.
  Staleness is now an ordinal 0..1 rank of idleness within the eligible
  cohort (most idle = 1), so the weights are commensurate: one unread
  message outranks any amount of idleness, while the most-idle agent still
  wins among equals — fair at any turn cadence.
* **Selection works in the default company.** With one agent per role, the
  niche guard (`min_per_organ`) made every fire impossible — selection
  pressure silently didn't exist. New `allow_backfilled_niche_fire`
  (default **true** in company config): the last cell of a role may be
  fired when the flow regenerates the niche (every promotion-engine fire
  opens a vacancy the cycle re-hires with a freshly bred cell). The
  extinction floor and density-dependent mortality budget still apply.
* **Promotions prefer the agent's own career track.** The engine picked the
  *oldest* open higher-rank vacancy regardless of role, so a star engineer
  could be "promoted" into a CMO slot. Vacancies on the agent's track
  (inverse of the demotion map) now come first, then the smallest rank jump.
* **Niche growth respects carrying capacity.** Proposed births now consume
  headroom one by one; a period with several under-served niches can no
  longer overshoot K (the extinction-floor check is unaffected).
* **Retiring a role can't orphan reports.** Reports were re-parented from a
  stale snapshot, which could leave active agents reporting to a manager
  fired earlier in the same retirement; records are re-fetched per fire.
* **Hire-time breeding uses the configured period scale** (was hardcoded to
  one period per *turn*, producing labels like P0119 on a different axis
  from reviews).
* Consistency/polish: `/metrics` counts pending approvals the same way
  vitals does (`status='pending'`); the Settings "Test Connection" preview
  strips tool-call markup instead of dumping mock internals; stale
  `dashboard_auth` config comment corrected.

## Unreleased — Autonomy & robustness

Four fixes from a senior-engineering review, covered by
`tests/test_autonomy_fixes.py` and an updated `tests/test_reviews_kpis.py`:

* **One failing LLM call no longer kills the organism.** A backend error
  during a turn used to propagate uncaught and crash the whole run loop
  (silently, for the dashboard-started worker) — the per-agent backoff and
  circuit breaker never got a chance to work. `Scheduler.tick` now absorbs
  turn failures (the turn is recorded as failed, the agent backs off, the
  scheduler routes around it), and exhausting the global daily token budget
  stops the run *cleanly* with a message instead of a traceback.
* **The evolutionary cycle now runs autonomously.** When a review period
  completes mid-run, the scheduler closes it on its own: collect KPIs →
  finalize composites → promotion/demotion/fire (population-guarded) →
  organism tick (skills, playbooks, breeding) → fill vacancies → speciation
  (when enabled) → manager-review requests for the new period. Config:
  `auto_cycle_enabled` (default **true**). The manual CLI commands
  (`review run`, `promotion run`, `organism tick`, `speciation run`) still
  work and are idempotent alongside it.
* **An idle company no longer burns tokens.** Agents with no unread messages
  and no open tasks are skipped (`schedule_idle_agents`, default **false**) —
  previously every active agent was always scheduled, so a company with
  nothing to do still paid for turns nonstop. `ai-organism run` explains the
  stop ("agents idle — send a directive"), and the dashboard worker now runs
  with `--wait-for-work`: it stays alive polling for new directives instead
  of exiting when the org runs out of work.
* **Unverified task closures no longer earn full outcomes credit.** The KPI
  engine now applies the documented anti-gaming rule: a `done` task with no
  sibling `eval_score` earns half credit (Founder-created
  `allow_no_evidence` tasks keep full credit). Previously the code granted
  full credit, so self-created, self-closed tasks could inflate the
  composite that drives promotion and breeding.

## Unreleased — Public-hosting QA fixes

A senior-QA pass ahead of hosting the dashboard publicly. Five fixes, all
covered by `tests/test_qa_fixes.py`:

* **Docker build works again.** The `Dockerfile` copied a non-existent
  `ai-organism/` directory (the package is `ai_organism`), so the image —
  and therefore the whole compose paved-path — could not be built.
* **The paved path now ships with authentication.** The dashboard reads the
  token from the `AI_ORGANISM_DASHBOARD_TOKEN` env var (preferred; takes
  precedence over `data/.dashboard_token`). `docker-compose.yml` actually
  passes it through now, and the `Caddyfile` gives browsers a real login:
  HTTP basic auth at the edge, with Caddy injecting the bearer token
  upstream. Compose fails fast if the token or password hash is unset, and
  a one-shot `ai-organism-init` service creates the company on first boot
  of an empty volume (previously the dashboard 500'd with no DB).
* **`/healthz` is exempt from dashboard auth.** With a token configured, the
  container healthcheck got 401 → unhealthy → restart loop. Liveness probes
  can't send headers; the endpoint discloses nothing but liveness.
* **Switching LLM provider no longer carries the old API key along.** Saving
  Settings with the key field blank keeps the stored key only if the
  provider is unchanged; a provider switch clears it (and drops the orphaned
  keyring entry) instead of silently sending, say, your OpenAI key to
  Anthropic's API.
* **Escalations can be answered.** Each unanswered escalation now has a
  reply box (`POST /control/escalations/reply`); the Founder's decision goes
  back to the escalating agent as a directive (`in_reply_to` links them) and
  the page shows the escalation as ✓ answered with the decision inline.

## Unreleased — Ecosystem dashboard view

The three evolutionary controllers were CLI-only; now you can *watch* the company
self-regulate. New **Ecosystem** page (`/ecosystem`, nav between Lineage and Org
Chart; JSON at `/api/v1/ecosystem`) brings all three onto one screen:

* **Carrying capacity** — a logistic bar of living cells against the sustainable
  population the token budget supports, with the extinction-floor marker and the
  density-dependent cull budget for the period.
* **Niches** — every role as a species: cells, backlog, throughput, and a
  grow / steady / collapse verdict.
* **Genetic diversity & adaptive mutation** — per-role diversity bars, fitness
  trend, and the mutation rate the controller is currently choosing
  (explore vs. exploit).

Enforcement badges show which controllers are actually on. Verified with a real
headless-Chrome screenshot. New `templates/ecosystem.html`,
`_ecosystem_data`/`_ecosystem_view` in `web/app.py`, tests in
`tests/test_ecosystem.py`.

## Unreleased — Speciation (roles grow and go extinct by niche)

The third evolutionary loop. Population dynamics governs *deaths*; adaptive
mutation keeps births *varied*; this decides *which species grow or vanish* —
roles behave like species occupying ecological niches.

* **Growth into an open niche.** When a role's work piles up faster than its
  cells can close it (backlog per cell over a threshold) *and* the ecosystem has
  carrying-capacity headroom, the species grows: a vacancy opens and
  `fill_open_vacancies` adds a fresh, bred cell. This is the logistic-growth
  (births) half — the population expands toward `K` only where there's demand
  and room.
* **Extinction of a collapsed niche.** A role with no backlog, no throughput and
  no activity over a window has lost its niche; its idle cells are retired (no
  backfill), freeing energy. The population floor is always respected — niche
  dynamics never drives the company below its minimum viable size.
* New `ai_organism/organism/niche.py` (`NicheDynamics` — `assess`/`propose`/
  `apply`, idempotent per `(period, kind, role)` via `evolution_events`),
  opt-in `speciation_enabled` + `niche_*` knobs on `CompanyConfig` (default off,
  like org evolution), **`ai-organism niche`** (read each role as a niche) and
  **`ai-organism speciation run -p <period> [--apply] [--fill]`**. Tests in
  `tests/test_niche.py`. True *new-role* invention still routes through the LLM
  `role_proposals` path; this handles growth/retirement of existing roles.

## Unreleased — Adaptive mutation (selection doesn't consume its own diversity)

Selection *spends* genetic diversity: each generation the elites breed and a
role's genomes drift toward near-clones, so evolution stalls on a local optimum —
lots of breeding, no improvement. The breeder now closes that loop the way real
evolutionary search does, with **adaptive mutation**.

* **Diversity sensor.** `genome_diversity(role)` measures the mean pairwise
  Jaccard distance over a role's recent genomes' doctrine items (0 = clones,
  1 = disjoint). `fitness_stagnating(role)` flags a fitness plateau.
* **Controller.** `adaptive_mutation(diversity, …)` raises the mutation
  probability *and* strength when a pool converges or its fitness plateaus
  (explore to escape the optimum), and lowers them when the pool is diverse and
  still climbing (exploit what works) — clamped to a configurable band. The fixed
  `organism_mutation_prob` is now just the baseline it adapts around.
* **Stronger mutations when stuck.** `mutate(..., strength=)` absorbs more skill
  lessons and sheds stale doctrine faster as strength rises, churning a converged
  pool back open (genetic drift) instead of polishing a clone.
* New `ai_organism/organism/diversity.py`; adaptive knobs on
  `CompanyConfig`/`OrganismConfig` (`organism_adaptive_mutation` on by default,
  `…_diversity_target/_gain`, `…_mutation_prob_min/_max`, `…_stagnation_boost`);
  the chosen `mutation_prob`/`strength`/`diversity` are recorded in the
  `organism.breed` audit; and **`ai-organism diversity`** shows each organ's
  diversity, fitness trend, and the mutation rate it drives. Tests in
  `tests/test_diversity.py`.

## Unreleased — Population dynamics (selection that can't go extinct)

The company is now an **ecosystem**, not a roster with a kill-switch. Firing is
still real selection, but it runs inside the laws that keep real populations
alive — so a bad stretch can no longer wipe the whole company.

* **Carrying capacity from energy.** The daily token budget *is* the
  environment's carrying capacity `K` (cells it can sustain ≈ `budget ÷ per-capita
  daily tokens`, estimated from recent turns). Population self-regulates toward
  it.
* **Density-dependent mortality.** Selection intensity tracks crowding: at/over
  capacity the weak are culled hard; with energy headroom mortality relaxes and
  even underperformers survive (the logistic r–K story from ecology). At most a
  bounded fraction of the population can be fired in any one period.
* **Extinction floor + niche protection.** Never fire below a minimum viable
  population, and never fire the *last* cell of an organ (role) — losing the last
  of a kind collapses a capability. Worst-first: when the mortality cap binds,
  the least-fit go first (selection, not lottery).
* **Spared, not forgiven.** An agent the ecosystem can't afford to lose this
  period is *spared* and kept on a strike, so it stays first in line for culling
  once there's room — selection is deferred, not cancelled.
* New `ai_organism/organism/population.py` (`PopulationDynamics`), a
  `population:` block in `company.yaml` (`CompanyConfig.population`, enabled by
  default for real companies), and **`ai-organism population`** to read the
  ecosystem — capacity, crowding, selection pressure, floor. The low-level
  `PromotionEngine` stays unguarded unless a policy is passed, so raw-selection
  remains testable. The demote-fallback fire path is guarded too. Tests in
  `tests/test_population.py` (incl. "a catastrophic period can't wipe the org").

## Unreleased — Deep-review hardening

Fixes from a full engine review (bugs + logic + robustness):

* **Vitality no longer decays forever.** `compute_vitals` counted *all-time*
  escalations, so any long-lived company eventually pinned to `feverish`
  regardless of whether those escalations were handled (escalations have no
  "resolved" state). Escalation pressure is now bounded to a recent window
  (`ESCALATION_WINDOW_MINUTES`, 24 h) so stress/stability reflect *current*
  load and age out. Regression test added.
* **Circuit breaker ignores cancellation.** The LLM gateway counted
  `asyncio.CancelledError` / `KeyboardInterrupt` toward consecutive failures, so
  a Ctrl-C mid-call could trip the breaker. Cancellation now re-raises without
  penalty; only genuine backend errors count.
* **Turn finalization is atomic.** The `turn_runs` "done" receipt is now written
  in the *same* transaction as the `turns` row. Previously a crash in the gap
  could leave a successful-but-unfinalized turn to be swept as `crashed` and
  re-run (double work, double spend).
* **Token accounting can't silently vanish.** Per-agent daily token totals are
  now upserted, so a missing `scheduler_state` row can no longer swallow a turn's
  usage and defeat the daily budget cap.
* **`_pid_alive` permission semantics.** A permission error now means "exists,
  not ours → alive" (Unix `EPERM`, Windows `ERROR_ACCESS_DENIED`) instead of
  "dead", so a peer's in-flight turn is never swept just because it isn't
  inspectable. Docstring corrected to match.
* **Dead code / dead guards removed.** Deleted the never-called
  `GenomeStore.update_fitness` (superseded by `record_outcome`) and a no-op
  loop guard in `top_elites_by_role` (replaced with a real bound).
* **Stability now models homeostasis, not headcount permanence.** The vitality
  *stability* sub-score used an all-time `fired / (active + fired)` ratio, so
  firing underperformers — the whole point of the organism — permanently
  depressed vitality. It now reads *unhealed wounds*: open vacancies (opened on a
  performance fire, healed when breeding refills them) relative to body size.
  Apoptosis-then-regeneration restores stability; only losses the org can't
  regenerate erode it.
* **Dashboard auth now gates reads too.** When a `.dashboard_token` is
  configured, HTML pages and `*.partial` polling endpoints require the bearer
  token as well — previously they served the full org state unauthenticated even
  with auth enabled. Federation endpoints remain exempt (peers authenticate with
  their own bearer/HMAC). Intended for deployments behind a header-injecting
  proxy; localhost use is unaffected (no token = no auth, the default).

## Unreleased — Vital signs & living-company identity

* **`ai-organism demo` — bring it to life in one command.** Fast-forwards a
  believable, *already-lived* organism with no API key: a seeded org, several
  generations of evolved genomes with real lineage and rising fitness, a backlog
  of finished work, a stream of life events, and a climbing heartbeat — so the
  Overview, Organism, Evolution and Lineage views are immediately compelling
  rather than empty. Deterministic and offline; refuses to clobber a real company
  without `--reset`. New `ai_organism/demo.py` (`build_demo`).
* **Canvas polish.** The living-organism view now pre-settles its force layout so
  the colony opens already spread out, with larger, luminous cells (bright core →
  health colour → glow) and a gold Founder at the crown. *Verified with real
  headless-Chrome screenshots of every page.*

* **Lineage — the genome family tree.** A new `/lineage` view (and
  `GET /api/v1/phylogeny`) renders the whole genome forest as a layered
  phylogenetic tree: generation runs top→down, curved lines trace crossover
  parentage, and each node is tinted by fitness (larger = active, smaller =
  retired ancestor). Backed by `ai_organism/phylogeny.py` reading `genomes` +
  `genome_lineage`; the page reveals generation-by-generation with edges that
  draw themselves in.
* **Cinematic motion pass.** A single, shared motion vocabulary now governs the
  whole dashboard: slow, eased, blur-in entrance reveals with a graceful stagger;
  **cross-document View Transitions** so navigating between pages crossfades like
  a film scene change (with the top bar anchored across the cut); the vitality
  ring **sweeps** from empty to its reading like a settling dial; lineage edges
  draw in and cells scale up; hovers and the canvas were slowed for a calmer,
  more deliberate feel; and live panels poll on a gentler cadence so the UI
  breathes instead of flickering. All of it respects `prefers-reduced-motion`.

* **Evolution learning curve — the proof it works.** A new `/evolution` view (and
  `ai-organism evolution-curve`, `GET /api/v1/evolution`) charts **mean genome
  fitness against generation** and calls the trend: *Improving / Holding / Declining*,
  with slope (fitness gained per generation), net delta, and the fittest generation.
  This is the answer to "is the breeding actually compounding, or is it theater?"
  Backed by `ai_organism/evolution_curve.py` (prefers recorded genome fitness;
  falls back to a *projected* basis from agents' latest review scores by the
  generation they run, so the curve is meaningful immediately).
* **Genome fitness is finally wired (dead code → live signal).** `GenomeStore`
  gained `record_outcome()` (an EMA fold of realised composite scores), and
  `ReviewPeriod.finalize()` now records each agent's composite onto the genome it
  ran. The previously-never-called `genomes.fitness` column now carries real
  selection pressure — feeding the learning curve, the `adaptation` vital, and
  `genome show` lineage.

* **The Organism — a living canvas.** A new `/organism` dashboard view renders the
  whole company as an animated, force-directed colony: each agent is a **cell that
  pulses while it's thinking**, colored by health (its latest composite KPI),
  sized by authority and tagged with its genome generation; reporting lines are
  springs; and messages travel as **glowing particles** between cells (directives
  from the Founder, escalations back, peer reviews) in real time, with birth and
  death animations as the org hires and fires. Pure-canvas, no JS dependencies.
  Backed by `ai_organism/graph.py` `organism_graph()` (Founder + cells + edges +
  recent flows) and `GET /api/v1/organism`; the page polls every 3s.

* **The organism has vital signs.** New `ai_organism/vitals.py` reads the existing
  SQLite telemetry and renders it as the signals of a living thing: a composite
  **vitality** score (0–100), a **pulse** (turns/min), a **metabolism** (tokens/min),
  **evolution** depth (genome generation + mean fitness), and a **stress** load —
  all rolled into an organism **state** (`dormant → awakening → thriving / steady /
  strained → feverish / resting`). Pure read, safe to poll, fully unit-tested.
* **See it four ways.** A new `ai-organism vitals` CLI command renders a vital-signs
  panel (and `ai-organism status` now leads with the organism's state); the dashboard
  Overview gains a live **Vital Signs** hero panel with a vitality ring and a beating
  pulse (refreshes every 3s); `GET /api/v1/vitals` exposes the same data as JSON; and
  the Prometheus `/metrics` endpoint now publishes `ai_organism_vitality`,
  `_pulse_bpm`, `_metabolism_tpm`, `_stress`, and `_generation` gauges so external
  monitoring can alert on a flatlining or feverish organism.
* **Adaptation reads the real signal.** The *adaptation* vital is the mean of each
  active agent's most-recent finalized `composite` KPI — the same substrate that
  drives elite selection for breeding — rather than the vestigial, never-written
  `genomes.fitness` column (which would have left the readout blank in practice).
* **A heartbeat you can watch.** The scheduler now records a throttled vital-signs
  snapshot after every completed turn (new `vitals_snapshots` table, schema
  migration **v12**; bounded retention + opportunistic prune). The dashboard's
  Vital Signs panel renders these as a live **SVG sparkline** — vitality over
  recent activity — that fills in as the organism works. `vitals.record_snapshot`
  self-throttles and `vitals.vitals_series` reads the trace oldest→newest.
* **Lifecycle feed.** New `ai_organism/lifecycle.py` translates the `audit_log`
  into a plain-language, biological narrative — "🐣 a cell was born as an
  engineer", "🧬 a new genome was bred", "⬆️ Ada was promoted", "🍂 Bell was let
  go" — surfaced as a live **Life Events** panel on the Overview
  (`/lifecycle.partial`). Genesis-genome and pure-plumbing events are filtered out.
* **Living roster.** The Org Chart became a **Living Roster**: every agent now
  shows a health dot (from its latest composite KPI), its genome **generation**,
  and its fitness %, so the hierarchy reads as a population with DNA and health
  rather than a static tree.
* **Identity pass.** README and dashboard copy reframed around the living-company
  identity — heartbeat, metabolism, vitality, and evolutionary lineage — so the
  product *feels* like the AI organism it already is under the hood.

## Multi-provider UI & release hardening

* **Dashboard clarity pass.** Agents are shown **by name everywhere** (Messages,
  Audit, Org chart, Agent pages, activity feed) instead of raw UUIDs, via a
  shared `agent_link` template macro. The Overview now shows a **first-run
  guidance banner** — "Connect an AI provider" when no key is set, then "You're
  ready to launch" with a one-click Start — and the topbar status badge is
  truthful (**Running / Idle / Paused / Shutdown**) rather than always "Live".
  Messages filters became dropdowns (type + agent) instead of free-text UUID
  fields; the Settings "resolved from" jargon now reads in plain language
  (Saved here / Environment / Default); the Start control is a primary CTA; and
  the browser tab gets a favicon.

* **Pick your AI provider from the dashboard.** New **Settings** page to choose
  the provider, model, and API key without editing env vars. Supports Anthropic,
  OpenAI, Google Gemini, DeepSeek, Kimi (Moonshot), GLM (Zhipu), Qwen
  (DashScope), any local OpenAI-compatible server, Ollama, and the offline mock.
  Includes a live **Test Connection** button. Settings persist in a new
  single-row `llm_settings` table (schema migration v11) and a running
  `ai-organism run` **hot-reloads** the backend when you change it.
* **Secure API key storage.** Keys are stored in the OS keyring when available
  (`pip install "ai-organism[secure]"`), with a gitignored-DB fallback; the DB
  file is chmod `0o600` and the raw key is never rendered or audited.
* **Live model listing** for every provider (`/models`, Anthropic `/v1/models`,
  Ollama `/api/tags`) via a "refresh list" control, falling back to curated
  suggestions.
* **Per-call retry/backoff** on transient LLM errors (HTTP 408/425/429/5xx,
  timeouts, connection resets) honoring `Retry-After`; tunable via
  `AI_ORGANISM_LLM_RETRIES` / `AI_ORGANISM_LLM_RETRY_BASE_DELAY`.
* **Start/stop the scheduler from the dashboard** — supervised background worker
  with live running/idle status; active provider and today's token spend vs.
  daily budget surfaced on the Overview page (auto-refreshing every 3s). **Stop**
  is worker-scoped (terminates that process) and does not flip the company-wide
  shutdown flag; the CLI `run` loop now honors pause/shutdown on every tick.
* **Dashboard sign-in removed by default.** `ai-organism init` no longer creates
  a `data/.dashboard_token`; the only secret the dashboard asks for is the LLM
  API key (Settings). Bearer-token gating is now opt-in via `dashboard_auth`
  (`off` / `auto` / `on`) for proxied deployments.
* **Directives target agents by name** — the Overview "Send a Directive" form now
  has a dropdown of active agents instead of requiring a raw agent UUID.
* **CLI now honors `AI_ORGANISM_ROOT`** (matching the dashboard) plus a new
  global `--root` option, so `init` no longer writes to the wrong directory.

## 1.2.0 — Governance & trust

This release adds the governance, trust, and deployment controls needed to run
AI Organism inside an organization with non-trivial trust requirements: RBAC,
human-in-the-loop approvals, verifiable outcomes, a tamper-evident audit log,
hardened federation, and a container-based deploy path.

### Schema (single append-only migration)

* `tasks.evidence_uri`, `tasks.evaluator_id`, `tasks.allow_no_evidence`,
  `tasks.eval_score` — sibling-evaluated outcomes.
* `federation_peers.hmac_secret`, `rate_limit_per_min`, `bucket_tokens`,
  `bucket_ts` — HMAC + token-bucket rate-limit.
* `federation_seen(request_id PK)` — replay protection.
* `promotion_events(period, agent_id, kind UNIQUE)`,
  `evolution_events(period, kind, target_id UNIQUE)` — structured idempotence.
* `audit_anchors(id, ts, from_id, to_id, root_hash, sink)` — Merkle anchors.
* `jobs(id, ts, agent_id, tool, args_json, status, result_json, finished_ts, kind)`
  — async background tools.

`SCHEMA_VERSION = 9`. Migration is append-only and idempotent.

### Features

1. **RBAC enforcement** — `ai_organism/org/authz.py` predicates wired into
   `task.assign`, `task.close`, hire/fire flows. Founder bypass via
   `actor_id=None`.
2. **HITL approvals** — runtime parks calls to tools tagged
   `requires_approval=True` (`shell.exec`, `federation.send`,
   `role.propose`, `memory.adopt`). Approve via `ai-organism approval approve
   <id>` or `deny <id>`. Toggle with `hitl_enabled` in `company.yaml`.
3. **Native function-calling scaffold** — `LLMRequest.tools` /
   `LLMResponse.tool_calls` fields added; backends opt-in.
4. **Ground-truth gate** — `Scheduler.__init__` refuses to start when
   `allow_self_grading=true` without sufficient founder/sibling evidence.
5. **Verifiable outcomes** — `task.evaluate` (sibling-only) writes
   `eval_score`; `KPICollector.compute_outcomes` weights done-task
   priorities by `eval_score` when set.
6. **Federation hardening** — HMAC-SHA256 over `ts.nonce.body`, replay
   table, body-byte cap, per-peer token-bucket rate limit, strict
   `in_reply_to` lookup.
7. **Audit anchoring** — `ai-organism audit anchor [--from-id N --to-id M
   --sink path]` exports a Merkle root over hashed audit rows; `ai-organism
   audit verify --strict-after <id>` refuses pre-hash-chain rows.
8. **Event tables** — `_previously_applied`/`_record_applied` in
   promotion/evolution use the new event tables (PK-enforced) with a
   legacy `audit_log` fallback.
9. **Deploy paved path** — `Dockerfile` (multi-stage, non-root UID),
   `docker-compose.yml` + `Caddyfile`, `/healthz` + `/metrics`
   Prometheus exposition, `ai-organism backup --to`/`ai-organism restore --from`.
10. **Async jobs** — `ai_organism/jobs.py` `JobsRegistry` + `jobs.poll` /
    `jobs.list` tools; `Scheduler._drain_jobs` runs deferred work between
    agent ticks; `shell.exec` and `federation.send` accept
    `background=true`.

### Config additions (`CompanyConfig`)

* `allow_self_grading: bool = False` (bootstrap YAML defaults to `true`
  for backward-compat — flip in production).
* `audit_strict_after_id: int = 0`
* `tools_self_grantable: list[str] = []`
* `hitl_enabled: bool = True`
* `federation_hmac_required: bool = False`
* `federation_max_body_bytes: int = 65536`
* `federation_default_rate_per_min: int = 60`
* `jobs_enabled: bool = True`
* `evidence_required: bool = False`

### Tests

* `tests/test_governance.py` covers RBAC predicates, evidence weighting,
  HMAC sign/verify, replay blocking, Merkle anchor stability, jobs
  claim/finish, ground-truth gate refusal, and event-table uniqueness.
* The full suite is offline (mock backend) and passes on a fresh checkout.

# Hosting AI Organism on your own domain

Two paved paths, two different trust models. Pick the one that matches what
you're exposing:

| | **Private company** | **Public playground** |
|---|---|---|
| Compose file | `docker-compose.yml` | `docker-compose.playground.yml` |
| Caddyfile | `Caddyfile` | `Caddyfile.playground` |
| Who gets in | You (basic auth + bearer token) | Anyone; email+password accounts lock kept companies to their owner |
| Companies | One, yours | Many, one per visitor |
| Backend | Your API key | Each visitor connects their own key (guided setup; free Gemini keys work) |
| Web/shell tools | As you configure | Disabled per tenant, always |

Both need: a Linux host with Docker (a $5–10/month VPS with 2 GB RAM is
plenty for a playground), your domain's DNS **A record**
(and AAAA if you have IPv6) pointed at it, and ports **80 + 443** open.
Caddy obtains and renews the TLS certificate automatically.

---

## Path A — a public playground demo

Visitors open your domain, name a company, and get their own living org with
the full Founder dashboard — chat, directives, evolution, model tiers. Each
tenant is a completely separate AI Organism root (own SQLite DB, own config,
own saved API keys) under the `playground-data` volume.

```bash
git clone <your-repo> && cd <your-repo>
cat > .env <<'EOF'
PLAYGROUND_DOMAIN=play.yourdomain.com
# Optional:
# PLAYGROUND_MAX_TENANTS=50
# PLAYGROUND_TTL_HOURS=48
# PLAYGROUND_TOKEN_BUDGET=25000
EOF
docker compose -f docker-compose.playground.yml up -d --build
```

Then open `https://play.yourdomain.com/playground`.

**What each visitor gets** — a fully isolated company root (own SQLite DB,
own `company.yaml`, own secrets), configurable end-to-end from *their*
dashboard's Settings page:

- **Company** — name and mission.
- **Provider** — bring-your-own API key (Anthropic, OpenAI, Gemini, local, …),
  stored only in their tenant's database.
- **Model tiers** — a different model per rank band, with per-provider keys
  and a live rank ladder.
- **GitHub habitat** — their own repository + fine-grained token; their
  agents clone it, branch, push and open PRs under their approval. Tokens
  live per-tenant, so any number of users can each connect their own GitHub.
- **🔐 Account** — email + password, created right on the landing page.
  A company created (or 📌 kept) while signed in is *owned*: it opens only
  for a browser signed in as its owner — the dispatcher checks this on
  every request, so a leaked `/join` link no longer gets a stranger in.
  Signing in from any other browser lists the user's companies again with
  everything (keys, tiers, habitat) exactly as configured. Passwords are
  scrypt-hashed; sessions are 30-day HttpOnly cookies; five failed logins
  lock the email for a minute.
- **📌 Keep** — companies normally dissolve after `PLAYGROUND_TTL_HOURS`.
  Keeping requires a signed-in account (kept companies hold real secrets)
  and both exempts the company from the sweep and locks it to that
  account. Companies created while signed in are owned + kept from birth.
  Anonymous companies keep the old capability model: whoever has the
  `/join/<tid>` link gets in, and they expire on schedule.
- **👀 Spectator links** — the share button next to each company copies a
  `/watch/<tid>/<token>` link: anyone holding it can browse the dashboard
  live (vitals, work, evolution) but every mutating route and the
  Settings page are blocked. Show your company off without handing over
  the controls.
- **The tour** — the landing page's "Tour a living company" opens a
  seeded, read-only showcase organism (five generations of evolution,
  shipped work, a beating heart) so first-time visitors see the product
  before creating anything. It rebuilds its "last 45 minutes" hourly,
  never expires, and never counts against the tenant cap.
- **First moves** — a fresh company's Chat page offers one-click starter
  directives, and sending any message or directive wakes the scheduler
  automatically — nobody has to find the Start button to get a reply.

**The guardrails you're relying on** (all applied automatically per tenant):

- `web_tools_enabled: false` — visitors' agents can't fetch the web from
  your server's IP.
- `shell_tools_enabled: false` — visitors can't execute commands on your
  host. The visitor *is* their tenant's Founder, so Founder-approval is not
  a boundary here; this master switch is. Never re-enable it on a shared
  deployment.
- A daily token budget per tenant, a hard cap on simultaneous tenants, and
  a TTL sweep that shuts down and deletes expired companies.
- Per-IP throttles on company creation (3/hour) and account signup
  (5/hour) — read from `X-Forwarded-For`, which Caddy sets — so one
  script can't fill the tenant cap and lock real visitors out.
- Tenants start with **no provider configured**. Each founder connects
  their own key through the dashboard's guided setup (`/welcome`) — a free
  Google AI Studio key is the suggested on-ramp. Keys are stored in that
  tenant's own database, invisible to other tenants, and your key is never
  involved.

**Things not to do:**

- Don't set `AI_ORGANISM_DASHBOARD_TOKEN` — accounts + join-link
  capabilities are the access model; a token would lock every visitor out.
- Don't run the playground container with your own API keys in its
  environment.
- Do back up the `playground-data` volume once users start **keeping**
  companies — kept tenants (and their saved keys/tokens) plus the
  `accounts.sqlite` user database live there indefinitely.
- There is no password-reset email (the playground sends no mail). If a
  user forgets their password, delete their row from
  `/data/accounts.sqlite` (`DELETE FROM users WHERE email='...'`) and have
  them sign up again with the same address — ownership is keyed by email,
  so their companies reattach automatically.
- GitHub habitats mean tenants' agents `git clone`/`push` from your server's
  IP using *their* tokens. That's the feature — but it's outbound traffic
  attributable to your host, so keep the tenant cap and budgets sensible.

**Sizing:** idle tenants are nearly free — CPU only ticks when a
tenant presses Run. Each actively-running tenant spawns one worker process;
at the default cap of 50 tenants a 2-vCPU / 2 GB VPS is comfortable.

## Path B — your own private company

One company, real API keys, locked behind a browser login. This is the stack
in `docker-compose.yml` + `Caddyfile` (dashboard + scheduler + Caddy):

```bash
docker run --rm caddy:2-alpine caddy hash-password --plaintext 'yourpassword'
cat > .env <<EOF
OPENAI_API_KEY=sk-...
AI_ORGANISM_DASHBOARD_TOKEN=$(openssl rand -hex 32)
DASHBOARD_USER=founder
DASHBOARD_PASSWORD_HASH=<output of the hash-password command>
EOF
# Edit Caddyfile: replace ai_organism.example.com with your domain.
docker compose up -d --build
```

The browser signs in with basic auth; Caddy injects the bearer token
upstream; the app enforces it on every route. Configure providers — and
per-rank **model tiers** — from the dashboard's Settings page once you're in.

---

## Checklist before going public

1. DNS A record → server IP; ports 80/443 open in the provider's firewall.
2. `docker compose ... up -d`, then watch `docker compose logs -f caddy`
   for the certificate issuance.
3. Visit `/playground/healthz` (playground) or `/healthz` (private) — both
   answer without auth and disclose nothing but liveness.
4. Playground only: create a throwaway company and confirm agents refuse
   `shell.exec`, `tests.run` and `web.fetch` (the Settings → run flow will show the
   refusals in the turn log).

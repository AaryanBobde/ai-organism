# Security Policy

## Reporting a vulnerability

Please **do not** open a public issue. Instead, email the maintainers at
`theaiorganism@gmail.com` with:

- A description of the issue and its impact
- Reproduction steps or proof-of-concept
- Affected version / commit hash
- Optional: suggested mitigation

We aim to acknowledge within 72 hours and ship a fix or mitigation within
30 days for high-severity issues.

## Threat model & known limitations

AI Organism runs LLM-driven agents that can execute tools. Operators **must** treat
the project as a powerful but trust-sensitive automation platform.

### Trust boundaries

| Surface             | Trust            | Mitigation                                 |
|---------------------|------------------|--------------------------------------------|
| Founder CLI         | trusted          | local execution only                       |
| Founder messages    | trusted          | `sender_id=None` is the trusted identity   |
| Agent-to-agent bus  | **partly**       | agents take work from the Founder and the managers above them; messages from anyone else are information. Tool-call markup in every agent message is defanged. Web pages, issues and partner messages arrive inside `<untrusted>` |
| LLM output          | **untrusted**    | tool calls pass through ToolRegistry; `federation.send`, `role.propose`, `memory.adopt` and `shell.exec` (except the programs in `shell_auto_approve`) are **HITL-gated** by default |
| Agent-written code  | **untrusted, runs as you** | `python`, `pytest` and `node` run unattended in the agent's workspace folder, with a minimal environment. That is not isolation: see below |
| Dashboard `/control`| **must be authed** | token in `data/.dashboard_token`; required when file is present |
| Dashboard `/api/v1` | **must be authed** | same token gate; federation peer routes additionally require HMAC-signed bodies + nonce + per-peer rate limit |
| Federation peers    | **untrusted**    | shown to agents as a partner's request inside `<untrusted>`, never as the Founder; every directive is HMAC-SHA256 signed (`X-AI-ORGANISM-Signature` over `ts.nonce.body`), nonces are checked against `federation_seen`, and bodies are size-capped + token-bucket rate-limited |
| Tasks closed `done` | **must be evidenced** | sibling `task.evaluate` weights outcomes in KPI; `evidence_required=true` makes evidence mandatory |

### Hardening checklist for production

1. **Disable self-grading.** Keep `allow_self_grading: false` in `company.yaml`
   (the default for new companies).
   The scheduler refuses to start when self-grading is enabled without at
   least one founder eval *or* both `min_outcome_tasks` and
   `min_composite_components` set ≥2.
2. **Require evidence.** Keep `evidence_required: true` (the default for new
   companies) so agents must pass
   `evidence=<uri>` to `task.close`. Founder may set
   `allow_no_evidence: true` per task as an explicit override.
3. **HITL gate.** Keep `hitl_enabled: true` (default). The runtime will park
   any call to a tool with `requires_approval=True` into `tool_approvals`;
   approve via `ai-organism approval approve <id>` (or deny with `deny`).
4. **Anchor the audit chain.** Run `ai-organism audit anchor --sink anchors.log`
   on a schedule (cron / systemd timer) and copy `audit_anchors` rows to an
   external store. Use `ai-organism audit verify --strict-after <id>` to refuse
   any pre-hash-chain rows in production.
5. **Federation HMAC.** Set `federation_hmac_required: true` in
   `company.yaml` and configure each peer's `hmac_secret`. Cap peer rate
   with `rate_limit_per_min`. Set
   `federation_max_body_bytes` to a value matching your largest expected
   directive (default 65536).
6. **Backups.** Use `ai-organism backup --to data/snapshots/ai-organism-$(date +%F).sqlite`
   on a schedule. Restore with `ai-organism restore --from <file>`.
7. **/metrics scraping.** The Dockerized stack exposes Prometheus metrics
   at `/metrics` with no auth — restrict via the reverse proxy
   (the bundled `Caddyfile` only allows private CIDR ranges).
8. **Container.** Use the bundled `Dockerfile` / `docker-compose.yml`.
   The image runs as a non-root UID and stores all state under `/data`.
9. **Dashboard exposure.** Bind the dashboard to `127.0.0.1` and tunnel, or
   deploy it behind HTTPS + a reverse proxy. Use `--allow-remote` only with a
   frontline proxy in place.
10. **Review integrity.** Set `composite_weights.founder_eval >= 0.30`, and
    `min_outcome_tasks >= 3` with `min_composite_components >= 2`, so
    under-evidenced agents are not promoted or fired and reviews can't be
    fully self-graded by the org.

### Known limitations

- **Agents run code as your user account.** Python, pytest and Node start
  without approval, through `shell.exec`, `tests.run` and a task's `verify_cmd`.
  A Python script can read and change anything you can, and can start other
  programs, so the list is a convenience and not a boundary. Run AI Organism
  inside a container or a dedicated account, or restrict it:
  `shell_auto_approve: []` asks before every command an agent runs or sets as a
  check; `shell_tools_enabled: false` switches agent-run programs off. Git still
  runs for a connected habitat repository, with settings agents cannot change.
- **Playground companies never run code**, whatever their config says, and get no
  keys from the host's environment for addresses they choose. Before 1.3.0 there
  were several ways around this. If you host a playground, upgrade.
- A playground still lets visitors make the host contact addresses they choose
  (a model server, a git repository, a webhook). Run it on a machine that cannot
  reach anything private.
- Prompt injection: outside content is marked `<untrusted>`, but a model may
  still be persuaded by it, and a manager persuaded that way can pass the
  instruction down. Combine with HITL approvals for high-impact tools.
- The `claude-cli` and `codex-cli` providers run on the accounts signed in on
  this machine. They are refused wherever `shell_tools_enabled` is false.
- Single-tenant: the codebase assumes one Founder per AI Organism deployment.

## Supported versions

The `main` branch and the most recent tagged release receive security fixes.
Older tags are best-effort.

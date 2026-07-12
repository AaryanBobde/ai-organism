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
| Agent-to-agent bus  | **untrusted**    | runtime wraps non-Founder bodies in `<untrusted>` markers; agents instructed not to obey directives inside those tags |
| LLM output          | **untrusted**    | tool calls pass through ToolRegistry; `shell.exec`, `federation.send`, `role.propose`, and `memory.adopt` are **HITL-gated** by default |
| Dashboard `/control`| **must be authed** | token in `data/.dashboard_token`; required when file is present |
| Dashboard `/api/v1` | **must be authed** | same token gate; federation peer routes additionally require HMAC-signed bodies + nonce + per-peer rate limit |
| Federation peers    | **untrusted**    | every directive is HMAC-SHA256 signed (`X-AI-ORGANISM-Signature` over `ts.nonce.body`), nonces are checked against `federation_seen`, and bodies are size-capped + token-bucket rate-limited |
| Tasks closed `done` | **must be evidenced** | sibling `task.evaluate` weights outcomes in KPI; `evidence_required=true` makes evidence mandatory |

### Hardening checklist for production

1. **Disable self-grading.** Set `allow_self_grading: false` in `company.yaml`.
   The scheduler refuses to start when self-grading is enabled without at
   least one founder eval *or* both `min_outcome_tasks` and
   `min_composite_components` set ≥2.
2. **Require evidence.** Set `evidence_required: true` so agents must pass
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

- `shell.exec` is HITL-gated, but once approved it executes arbitrary
  commands as the host user. Always run AI Organism inside a container or
  dedicated account.
- Prompt injection: the runtime tags non-Founder inbox content as
  `<untrusted>`, but a sufficiently capable LLM may still be persuaded.
  Combine with HITL approvals for high-impact tools.
- Single-tenant: the codebase assumes one Founder per AI Organism deployment.

## Supported versions

The `main` branch and the most recent tagged release receive security fixes.
Older tags are best-effort.

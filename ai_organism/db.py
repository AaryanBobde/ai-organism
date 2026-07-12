"""Central SQLite schema. All structured state lives here.

Schema versioning: `PRAGMA user_version` tracks the migration index. Every
incremental change appends a function to `_MIGRATIONS`. `init_db` runs any
unapplied migrations. Never edit a migration after it has shipped — append a
new one instead.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS agents (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    role          TEXT NOT NULL,
    rank          INTEGER NOT NULL,
    manager_id    TEXT,
    status        TEXT NOT NULL DEFAULT 'active',
    hire_date     TEXT NOT NULL,
    fire_date     TEXT,
    FOREIGN KEY (manager_id) REFERENCES agents(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_agents_manager ON agents(manager_id);
CREATE INDEX IF NOT EXISTS idx_agents_status  ON agents(status);

CREATE TABLE IF NOT EXISTS messages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    sender_id     TEXT,
    recipient_id  TEXT,
    kind          TEXT NOT NULL,
    subject       TEXT,
    body          TEXT NOT NULL,
    in_reply_to   INTEGER,
    FOREIGN KEY (sender_id)    REFERENCES agents(id) ON DELETE SET NULL,
    FOREIGN KEY (recipient_id) REFERENCES agents(id) ON DELETE SET NULL,
    FOREIGN KEY (in_reply_to)  REFERENCES messages(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_recipient ON messages(recipient_id, ts);
CREATE INDEX IF NOT EXISTS idx_messages_sender    ON messages(sender_id, ts);

CREATE TABLE IF NOT EXISTS tasks (
    id            TEXT PRIMARY KEY,
    parent_id     TEXT,
    owner_id      TEXT,
    creator_id    TEXT,
    title         TEXT NOT NULL,
    description   TEXT,
    status        TEXT NOT NULL DEFAULT 'open',
    priority      INTEGER NOT NULL DEFAULT 5,
    deadline_ts   TEXT,
    created_ts    TEXT NOT NULL,
    updated_ts    TEXT NOT NULL,
    FOREIGN KEY (parent_id) REFERENCES tasks(id)  ON DELETE CASCADE,
    FOREIGN KEY (owner_id)  REFERENCES agents(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_owner ON tasks(owner_id, status);

CREATE TABLE IF NOT EXISTS reviews (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    reviewer_id   TEXT,
    reviewee_id   TEXT NOT NULL,
    period        TEXT NOT NULL,
    kind          TEXT NOT NULL,
    score         REAL,
    rubric        TEXT,
    notes         TEXT,
    FOREIGN KEY (reviewee_id) REFERENCES agents(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_reviews_reviewee ON reviews(reviewee_id, period);

CREATE TABLE IF NOT EXISTS kpis (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id      TEXT NOT NULL,
    period        TEXT NOT NULL,
    metric        TEXT NOT NULL,
    value         REAL NOT NULL,
    FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_kpis_agent_period ON kpis(agent_id, period);

CREATE TABLE IF NOT EXISTS audit_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    actor_id      TEXT,
    event         TEXT NOT NULL,
    detail        TEXT,
    prev_hash     TEXT,
    hash          TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_event ON audit_log(event, ts);

-- HITL approval queue for high-impact tool calls.
CREATE TABLE IF NOT EXISTS tool_approvals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    agent_id      TEXT NOT NULL,
    tool          TEXT NOT NULL,
    args_json     TEXT NOT NULL,
    rationale     TEXT,
    status        TEXT NOT NULL DEFAULT 'pending',
    decided_ts    TEXT,
    decided_by    TEXT,
    decision_note TEXT,
    result_json   TEXT,
    FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_tool_approvals_status ON tool_approvals(status, ts);

CREATE TABLE IF NOT EXISTS turns (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    agent_id      TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    duration_ms   INTEGER NOT NULL DEFAULT 0,
    backend       TEXT NOT NULL,
    summary       TEXT,
    tier          TEXT,
    FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_turns_agent ON turns(agent_id, ts);

CREATE TABLE IF NOT EXISTS scheduler_state (
    agent_id              TEXT PRIMARY KEY,
    last_turn_ts          TEXT,
    pinned                INTEGER NOT NULL DEFAULT 0,
    enqueued              INTEGER NOT NULL DEFAULT 0,
    tokens_today          INTEGER NOT NULL DEFAULT 0,
    tokens_day            TEXT,
    last_seen_message_id  INTEGER NOT NULL DEFAULT 0,
    consec_fail_turns     INTEGER NOT NULL DEFAULT 0,
    next_eligible_ts      TEXT,
    FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS vacancies (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    role          TEXT NOT NULL,
    rank          INTEGER NOT NULL,
    manager_id    TEXT,
    opened_ts     TEXT NOT NULL,
    opened_reason TEXT,
    filled_by     TEXT,
    filled_ts     TEXT,
    FOREIGN KEY (manager_id) REFERENCES agents(id) ON DELETE SET NULL,
    FOREIGN KEY (filled_by)  REFERENCES agents(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_vacancies_open ON vacancies(filled_by, role);

CREATE TABLE IF NOT EXISTS gateway_lock (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    holder TEXT,
    acquired_ts REAL
);
INSERT OR IGNORE INTO gateway_lock (id, holder, acquired_ts) VALUES (1, NULL, NULL);

CREATE TABLE IF NOT EXISTS runtime_state (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS llm_settings (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    provider    TEXT NOT NULL,
    model       TEXT,
    base_url    TEXT,
    api_key     TEXT,
    updated_ts  TEXT NOT NULL,
    updated_by  TEXT
);

CREATE TABLE IF NOT EXISTS llm_provider_keys (
    provider    TEXT PRIMARY KEY,
    api_key     TEXT NOT NULL,
    updated_ts  TEXT NOT NULL,
    updated_by  TEXT
);

CREATE TABLE IF NOT EXISTS turn_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id      TEXT NOT NULL,
    started_ts    TEXT NOT NULL,
    finished_ts   TEXT,
    status        TEXT NOT NULL DEFAULT 'running',
    turn_id       INTEGER,
    error         TEXT,
    pid           INTEGER,
    FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE CASCADE,
    FOREIGN KEY (turn_id)  REFERENCES turns(id)  ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_turn_runs_status ON turn_runs(status, started_ts);

-- Founder-approved role-template self-rewrites.
CREATE TABLE IF NOT EXISTS role_proposals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    agent_id      TEXT,
    role          TEXT NOT NULL,
    new_yaml      TEXT NOT NULL,
    rationale     TEXT,
    status        TEXT NOT NULL DEFAULT 'pending',
    decided_ts    TEXT,
    decided_by    TEXT,
    decision_note TEXT,
    FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_role_proposals_status ON role_proposals(status, ts);

-- Cross-company federation.
CREATE TABLE IF NOT EXISTS federation_peers (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL UNIQUE,
    base_url      TEXT NOT NULL,
    token         TEXT NOT NULL,
    added_ts      TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'active'
);

CREATE TABLE IF NOT EXISTS federation_outbox (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    peer_id       INTEGER NOT NULL,
    kind          TEXT NOT NULL,
    payload_json  TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'pending',
    response_json TEXT,
    request_id    TEXT,
    FOREIGN KEY (peer_id) REFERENCES federation_peers(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_federation_outbox_status ON federation_outbox(status, ts);

CREATE TABLE IF NOT EXISTS federation_inbox (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    peer_name     TEXT,
    peer_id       INTEGER,
    kind          TEXT NOT NULL,
    request_id    TEXT,
    payload_json  TEXT NOT NULL,
    message_id    INTEGER,
    FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE SET NULL,
    FOREIGN KEY (peer_id)    REFERENCES federation_peers(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_federation_inbox_request ON federation_inbox(request_id);

-- Memory-inheritance marketplace.
CREATE TABLE IF NOT EXISTS memory_estates (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    fired_agent_id     TEXT NOT NULL,
    role               TEXT NOT NULL,
    archived_ts        TEXT NOT NULL,
    archive_path       TEXT,
    status             TEXT NOT NULL DEFAULT 'available',
    adopted_by         TEXT,
    adopted_ts         TEXT,
    sealed_ts          TEXT,
    FOREIGN KEY (adopted_by) REFERENCES agents(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_memory_estates_status ON memory_estates(status, archived_ts);

-- Energy economy: append-only per-agent ledger (tokens as currency).
CREATE TABLE IF NOT EXISTS energy_ledger (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    agent_id      TEXT NOT NULL,
    delta         REAL NOT NULL,
    reason        TEXT NOT NULL,
    ref           TEXT,
    FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_energy_agent ON energy_ledger(agent_id, id);

-- Sleep & dreams: one row per memory-consolidation pass.
CREATE TABLE IF NOT EXISTS sleep_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id      TEXT NOT NULL,
    ts            TEXT NOT NULL,
    last_entry_id INTEGER NOT NULL DEFAULT 0,
    lessons       INTEGER NOT NULL DEFAULT 0,
    tokens        INTEGER NOT NULL DEFAULT 0,
    note          TEXT,
    FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_sleep_agent ON sleep_log(agent_id, id);

-- Daily Founder briefings: one row per delivered report.
CREATE TABLE IF NOT EXISTS briefings (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    since_ts   TEXT,
    body_md    TEXT NOT NULL,
    facts_json TEXT,
    tokens     INTEGER NOT NULL DEFAULT 0,
    author_id  TEXT,
    message_id INTEGER,
    FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE SET NULL
);
"""


def _migrate_v1_inbox_cursor(conn: sqlite3.Connection) -> None:
    """Add scheduler_state.last_seen_message_id for existing DBs.

    The CREATE TABLE in SCHEMA already includes the column for fresh DBs;
    this migration only matters for DBs initialized at user_version=0.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(scheduler_state)")}
    if "last_seen_message_id" not in cols:
        conn.execute(
            "ALTER TABLE scheduler_state ADD COLUMN last_seen_message_id INTEGER NOT NULL DEFAULT 0"
        )


def _migrate_v2_runtime_state(conn: sqlite3.Connection) -> None:
    """Runtime control flags (paused / shutdown_requested)."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS runtime_state (key TEXT PRIMARY KEY, value TEXT)"
    )


def _migrate_v3_turn_runs(conn: sqlite3.Connection) -> None:
    """Per-turn execution log for crash recovery."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS turn_runs (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_id      TEXT NOT NULL,
            started_ts    TEXT NOT NULL,
            finished_ts   TEXT,
            status        TEXT NOT NULL DEFAULT 'running',
            turn_id       INTEGER,
            error         TEXT,
            pid           INTEGER,
            FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE CASCADE,
            FOREIGN KEY (turn_id)  REFERENCES turns(id)  ON DELETE SET NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_turn_runs_status ON turn_runs(status, started_ts)"
    )


def _migrate_v4_role_proposals(conn: sqlite3.Connection) -> None:
    """Founder-approved self-rewrites of role templates."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS role_proposals (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            ts            TEXT NOT NULL,
            agent_id      TEXT,
            role          TEXT NOT NULL,
            new_yaml      TEXT NOT NULL,
            rationale     TEXT,
            status        TEXT NOT NULL DEFAULT 'pending',
            decided_ts    TEXT,
            decided_by    TEXT,
            decision_note TEXT,
            FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE SET NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_role_proposals_status ON role_proposals(status, ts)"
    )


def _migrate_v5_federation(conn: sqlite3.Connection) -> None:
    """Cross-company federation peers + outbox/inbox."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS federation_peers (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            name      TEXT NOT NULL UNIQUE,
            base_url  TEXT NOT NULL,
            token     TEXT NOT NULL,
            added_ts  TEXT NOT NULL,
            status    TEXT NOT NULL DEFAULT 'active'
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS federation_outbox (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            ts            TEXT NOT NULL,
            peer_id       INTEGER NOT NULL,
            kind          TEXT NOT NULL,
            payload_json  TEXT NOT NULL,
            status        TEXT NOT NULL DEFAULT 'pending',
            response_json TEXT,
            request_id    TEXT,
            FOREIGN KEY (peer_id) REFERENCES federation_peers(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_federation_outbox_status ON federation_outbox(status, ts)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS federation_inbox (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            ts           TEXT NOT NULL,
            peer_name    TEXT,
            kind         TEXT NOT NULL,
            request_id   TEXT,
            payload_json TEXT NOT NULL,
            message_id   INTEGER,
            FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE SET NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_federation_inbox_request ON federation_inbox(request_id)"
    )


def _migrate_v7_gateway_lock_acquired_ts(conn: sqlite3.Connection) -> None:
    """Add `acquired_ts` to gateway_lock.

    Older `gateway.py` already referenced this column, so cross-process locking
    raised on AI_ORGANISM_GATEWAY_LOCK=1. The cross-process lock is now the
    default; this migration makes the schema match the code.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(gateway_lock)")}
    if "acquired_ts" not in cols:
        conn.execute("ALTER TABLE gateway_lock ADD COLUMN acquired_ts REAL")


def _migrate_v6_memory_estates(conn: sqlite3.Connection) -> None:
    """Memory-inheritance marketplace."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS memory_estates (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            fired_agent_id  TEXT NOT NULL,
            role            TEXT NOT NULL,
            archived_ts     TEXT NOT NULL,
            archive_path    TEXT,
            status          TEXT NOT NULL DEFAULT 'available',
            adopted_by      TEXT,
            adopted_ts      TEXT,
            sealed_ts       TEXT,
            FOREIGN KEY (adopted_by) REFERENCES agents(id) ON DELETE SET NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_estates_status ON memory_estates(status, archived_ts)"
    )


def _migrate_v8_business_grade(conn: sqlite3.Connection) -> None:
    """Business-grade hardening:
    - audit_log: add prev_hash + hash for tamper-evident chain.
    - scheduler_state: add consec_fail_turns + next_eligible_ts (per-agent backoff).
    - federation_inbox: add peer_id (so result lookup can bind to originating peer).
    - new tool_approvals table for HITL gate.
    All idempotent — safe to re-run.
    """
    audit_cols = {r[1] for r in conn.execute("PRAGMA table_info(audit_log)")}
    if "prev_hash" not in audit_cols:
        conn.execute("ALTER TABLE audit_log ADD COLUMN prev_hash TEXT")
    if "hash" not in audit_cols:
        conn.execute("ALTER TABLE audit_log ADD COLUMN hash TEXT")

    sched_cols = {r[1] for r in conn.execute("PRAGMA table_info(scheduler_state)")}
    if "consec_fail_turns" not in sched_cols:
        conn.execute(
            "ALTER TABLE scheduler_state ADD COLUMN consec_fail_turns "
            "INTEGER NOT NULL DEFAULT 0"
        )
    if "next_eligible_ts" not in sched_cols:
        conn.execute("ALTER TABLE scheduler_state ADD COLUMN next_eligible_ts TEXT")

    fed_cols = {r[1] for r in conn.execute("PRAGMA table_info(federation_inbox)")}
    if "peer_id" not in fed_cols:
        conn.execute("ALTER TABLE federation_inbox ADD COLUMN peer_id INTEGER")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tool_approvals (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            ts            TEXT NOT NULL,
            agent_id      TEXT NOT NULL,
            tool          TEXT NOT NULL,
            args_json     TEXT NOT NULL,
            rationale     TEXT,
            status        TEXT NOT NULL DEFAULT 'pending',
            decided_ts    TEXT,
            decided_by    TEXT,
            decision_note TEXT,
            result_json   TEXT,
            FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tool_approvals_status "
        "ON tool_approvals(status, ts)"
    )


def _migrate_v9_business_grade_v12(conn: sqlite3.Connection) -> None:
    """Business-grade hardening:
      * tasks: evidence_uri, evaluator_id, allow_no_evidence, eval_score
        — verifiable outcomes.
      * federation_peers: hmac_secret, rate_limit_per_min, bucket_tokens,
        bucket_ts — federation hardening.
      * federation_seen(request_id PK) — replay protection.
      * promotion_events(period, agent_id, kind UNIQUE) — structured
        idempotence.
      * evolution_events(period, kind, target_id UNIQUE) — same.
      * audit_anchors — external Merkle anchoring.
      * jobs — async background tools.
    All idempotent.
    """
    task_cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    if "evidence_uri" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN evidence_uri TEXT")
    if "evaluator_id" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN evaluator_id TEXT")
    if "allow_no_evidence" not in task_cols:
        conn.execute(
            "ALTER TABLE tasks ADD COLUMN allow_no_evidence INTEGER NOT NULL DEFAULT 0"
        )
    if "eval_score" not in task_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN eval_score REAL")

    fp_cols = {r[1] for r in conn.execute("PRAGMA table_info(federation_peers)")}
    if "hmac_secret" not in fp_cols:
        conn.execute("ALTER TABLE federation_peers ADD COLUMN hmac_secret TEXT")
    if "rate_limit_per_min" not in fp_cols:
        conn.execute(
            "ALTER TABLE federation_peers ADD COLUMN rate_limit_per_min "
            "INTEGER NOT NULL DEFAULT 60"
        )
    if "bucket_tokens" not in fp_cols:
        conn.execute("ALTER TABLE federation_peers ADD COLUMN bucket_tokens REAL")
    if "bucket_ts" not in fp_cols:
        conn.execute("ALTER TABLE federation_peers ADD COLUMN bucket_ts REAL")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS federation_seen (
            request_id TEXT PRIMARY KEY,
            peer_id    INTEGER,
            ts         TEXT NOT NULL,
            FOREIGN KEY (peer_id) REFERENCES federation_peers(id) ON DELETE SET NULL
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS promotion_events (
            period   TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            kind     TEXT NOT NULL,
            ts       TEXT NOT NULL,
            score    REAL,
            detail   TEXT,
            PRIMARY KEY (period, agent_id, kind)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS evolution_events (
            period    TEXT NOT NULL,
            kind      TEXT NOT NULL,
            target_id TEXT NOT NULL,
            ts        TEXT NOT NULL,
            detail    TEXT,
            PRIMARY KEY (period, kind, target_id)
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_anchors (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            ts        TEXT NOT NULL,
            from_id   INTEGER NOT NULL,
            to_id     INTEGER NOT NULL,
            root_hash TEXT NOT NULL,
            sink      TEXT
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ts          TEXT NOT NULL,
            agent_id    TEXT NOT NULL,
            tool        TEXT NOT NULL,
            args_json   TEXT NOT NULL,
            status      TEXT NOT NULL DEFAULT 'pending',
            result_json TEXT,
            finished_ts TEXT,
            kind        TEXT,
            FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_agent  ON jobs(agent_id, ts)")


def _migrate_v10_organism(conn: sqlite3.Connection) -> None:
    """The Learning Organism.

    Adds the substrate for *learning* across the lifecycle of agents:

    * `genomes`             — versioned role DNA (system-prompt sections,
                              traits, lineage, fitness). Active genomes
                              power running agents; retired ones serve as
                              breeding stock.
    * `genome_lineage`      — DAG of which genome was bred from which.
    * `genome_assignments`  — agent → genome currently in use.
    * `skill_cards`         — distilled "how to" extracted from evaluated
                              task closures. Inherited by new hires.
    * `skill_uses`          — usage telemetry for skills (success rate).
    * `playbooks`           — current per-role playbook (single row each).
    * `playbook_history`    — versioned snapshots, one per generation.
    * `organism_events`     — idempotence ledger for ``organism.tick``
                              (kinds: mine_skill, update_playbook,
                              breed_genome, assign_genome).

    Every CREATE is ``IF NOT EXISTS`` and every ALTER is column-existence
    guarded; this migration is fully idempotent and may be re-run.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS genomes (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            role          TEXT NOT NULL,
            generation    INTEGER NOT NULL DEFAULT 0,
            parent_a      INTEGER,
            parent_b      INTEGER,
            created_ts    TEXT NOT NULL,
            sections_json TEXT NOT NULL,
            system_prompt TEXT NOT NULL,
            fitness       REAL,
            uses          INTEGER NOT NULL DEFAULT 0,
            status        TEXT NOT NULL DEFAULT 'active',
            retired_ts    TEXT,
            note          TEXT,
            FOREIGN KEY (parent_a) REFERENCES genomes(id) ON DELETE SET NULL,
            FOREIGN KEY (parent_b) REFERENCES genomes(id) ON DELETE SET NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_genomes_role_status ON genomes(role, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_genomes_generation ON genomes(role, generation)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS genome_lineage (
            child_id  INTEGER NOT NULL,
            parent_id INTEGER NOT NULL,
            kind      TEXT NOT NULL,
            ts        TEXT NOT NULL,
            PRIMARY KEY (child_id, parent_id, kind),
            FOREIGN KEY (child_id)  REFERENCES genomes(id) ON DELETE CASCADE,
            FOREIGN KEY (parent_id) REFERENCES genomes(id) ON DELETE CASCADE
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS genome_assignments (
            agent_id    TEXT PRIMARY KEY,
            genome_id   INTEGER NOT NULL,
            assigned_ts TEXT NOT NULL,
            FOREIGN KEY (agent_id)  REFERENCES agents(id)  ON DELETE CASCADE,
            FOREIGN KEY (genome_id) REFERENCES genomes(id) ON DELETE CASCADE
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS skill_cards (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            role            TEXT NOT NULL,
            name            TEXT NOT NULL,
            precondition    TEXT NOT NULL,
            steps           TEXT NOT NULL,
            evidence_uri    TEXT,
            source_task_id  TEXT,
            source_agent_id TEXT,
            fitness         REAL NOT NULL DEFAULT 0.0,
            uses            INTEGER NOT NULL DEFAULT 0,
            successes       INTEGER NOT NULL DEFAULT 0,
            created_ts      TEXT NOT NULL,
            retired_ts      TEXT,
            status          TEXT NOT NULL DEFAULT 'active',
            UNIQUE (role, name),
            FOREIGN KEY (source_task_id)  REFERENCES tasks(id)  ON DELETE SET NULL,
            FOREIGN KEY (source_agent_id) REFERENCES agents(id) ON DELETE SET NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_skill_cards_role ON skill_cards(role, status, fitness)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS skill_uses (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            skill_id  INTEGER NOT NULL,
            agent_id  TEXT NOT NULL,
            task_id   TEXT,
            ts        TEXT NOT NULL,
            success   INTEGER,
            FOREIGN KEY (skill_id) REFERENCES skill_cards(id) ON DELETE CASCADE,
            FOREIGN KEY (agent_id) REFERENCES agents(id)      ON DELETE CASCADE,
            FOREIGN KEY (task_id)  REFERENCES tasks(id)       ON DELETE SET NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_skill_uses_skill ON skill_uses(skill_id, ts)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS playbooks (
            role        TEXT PRIMARY KEY,
            version     INTEGER NOT NULL DEFAULT 1,
            body_md     TEXT NOT NULL,
            period      TEXT,
            updated_ts  TEXT NOT NULL
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS playbook_history (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            role        TEXT NOT NULL,
            version     INTEGER NOT NULL,
            body_md     TEXT NOT NULL,
            period      TEXT,
            generated_ts TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_playbook_history_role ON playbook_history(role, version)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS organism_events (
            period    TEXT NOT NULL,
            kind      TEXT NOT NULL,
            target_id TEXT NOT NULL,
            ts        TEXT NOT NULL,
            detail    TEXT,
            PRIMARY KEY (period, kind, target_id)
        )
        """
    )


def _migrate_v11_llm_settings(conn: sqlite3.Connection) -> None:
    """Single-row LLM provider settings, editable from the dashboard.

    Stores the active provider, model, base_url override and API key. Lives in
    the gitignored data/ DB (same trust boundary as data/.dashboard_token), not
    in the committed config/company.yaml.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS llm_settings (
            id          INTEGER PRIMARY KEY CHECK (id = 1),
            provider    TEXT NOT NULL,
            model       TEXT,
            base_url    TEXT,
            api_key     TEXT,
            updated_ts  TEXT NOT NULL,
            updated_by  TEXT
        )
        """
    )


def _migrate_v12_vitals_snapshots(conn: sqlite3.Connection) -> None:
    """Time series of organism vital signs, for the dashboard heartbeat sparkline.

    Append-only; one row per throttled snapshot taken by the scheduler loop.
    Read by ``vitals.vitals_series`` (oldest→newest) to draw the trend.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS vitals_snapshots (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            ts             TEXT NOT NULL,
            state          TEXT NOT NULL,
            vitality       INTEGER NOT NULL,
            pulse_bpm      REAL NOT NULL,
            metabolism_tpm REAL NOT NULL,
            stress         INTEGER NOT NULL,
            generation     INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_vitals_snapshots_ts ON vitals_snapshots(ts)"
    )


def _migrate_v13_task_verify_cmd(conn: sqlite3.Connection) -> None:
    """Auto-verified outcomes: creator-authored check command per task.

    When set, closing the task 'done' runs the command in the owner's
    workspace; pass → auto eval_score (evaluator 'verifier:auto'),
    fail → close refused. See ai_organism/tasks/verify.py.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    if "verify_cmd" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN verify_cmd TEXT")


def _migrate_v14_artifacts(conn: sqlite3.Connection) -> None:
    """Deliverables: files attached to a task at closure.

    Each row points at a frozen copy under data/deliverables/<task_id>/,
    written by `ai_organism.tasks.artifacts.ArtifactStore.attach` when the
    owner closes the task with `artifacts=...`. Read by the dashboard's
    Work board / Deliverables views and `ai-organism deliverables`.
    No FK on task_id: artifacts must survive any future task pruning.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS artifacts (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id      TEXT NOT NULL,
            agent_id     TEXT,
            name         TEXT NOT NULL,
            stored_path  TEXT NOT NULL,
            size_bytes   INTEGER NOT NULL,
            content_type TEXT,
            created_ts   TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_artifacts_task ON artifacts(task_id)")


def _migrate_v16_economy(conn: sqlite3.Connection) -> None:
    """Energy economy: per-agent energy ledger + task bounties.

    ``energy_ledger`` is append-only; an agent's balance is SUM(delta).
    Reasons: seed | turn | escrow | refund | bounty | grant (see
    ai_organism/organism/economy.py). ``tasks.bounty`` records the energy a
    task pays its owner on a 'done' close (escrowed from an agent creator's
    own balance; minted when the Founder is the creator).
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS energy_ledger (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            ts       TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            delta    REAL NOT NULL,
            reason   TEXT NOT NULL,
            ref      TEXT,
            FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_energy_agent ON energy_ledger(agent_id, id)"
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    if "bounty" not in cols:
        conn.execute(
            "ALTER TABLE tasks ADD COLUMN bounty INTEGER NOT NULL DEFAULT 0"
        )


def _migrate_v15_turn_tier(conn: sqlite3.Connection) -> None:
    """Model tiers: record which cognitive tier served each turn.

    NULL/empty = the default backend (no tiers configured, or the agent's
    rank fell outside every band). Lets per-tier metabolism be queried and
    gives the economy its cost basis. See ai_organism/llm/tiers.py.
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(turns)")}
    if "tier" not in cols:
        conn.execute("ALTER TABLE turns ADD COLUMN tier TEXT")


def _migrate_v17_sleep_log(conn: sqlite3.Connection) -> None:
    """Sleep & dreams: per-agent memory-consolidation history.

    One row per dream: which episodic entries were covered
    (``last_entry_id`` cursor into the agent's episodic DB), how many
    lessons were kept, and the tokens the dream cost. The interval throttle
    reads the latest row. See ai_organism/agent/sleep.py.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sleep_log (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            agent_id      TEXT NOT NULL,
            ts            TEXT NOT NULL,
            last_entry_id INTEGER NOT NULL DEFAULT 0,
            lessons       INTEGER NOT NULL DEFAULT 0,
            tokens        INTEGER NOT NULL DEFAULT 0,
            note          TEXT,
            FOREIGN KEY (agent_id) REFERENCES agents(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sleep_agent ON sleep_log(agent_id, id)"
    )


def _migrate_v18_briefings(conn: sqlite3.Connection) -> None:
    """Daily Founder briefings — one row per delivered report.

    ``body_md`` is what the Founder read; ``facts_json`` is the structured
    fact sheet it was written from; ``message_id`` points at the chat
    message that delivered it (the Founder replies to that message to
    steer). The interval throttle reads the latest row. See
    ai_organism/briefing.py.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS briefings (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            ts         TEXT NOT NULL,
            since_ts   TEXT,
            body_md    TEXT NOT NULL,
            facts_json TEXT,
            tokens     INTEGER NOT NULL DEFAULT 0,
            author_id  TEXT,
            message_id INTEGER,
            FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE SET NULL
        )
        """
    )


def _migrate_v19_llm_provider_keys(conn: sqlite3.Connection) -> None:
    """Per-provider API keys, so model tiers can span providers.

    ``llm_settings`` holds exactly one key (the active default backend's).
    Tiers bind *other* providers to rank bands; their keys live here, one row
    per provider, written by the dashboard's Model Tiers form. Same trust
    boundary as ``llm_settings`` (gitignored data/ DB, keyring when available).
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS llm_provider_keys (
            provider    TEXT PRIMARY KEY,
            api_key     TEXT NOT NULL,
            updated_ts  TEXT NOT NULL,
            updated_by  TEXT
        )
        """
    )


def _migrate_v20_jobs_pid(conn: sqlite3.Connection) -> None:
    """Record which process claimed a background job.

    ``JobsRegistry.claim_next`` flips a job to 'running' before invoking the
    tool. If that worker dies mid-job the row stayed 'running' forever and the
    agent's ``jobs.poll`` reported "running" for the life of the company —
    there was no equivalent of ``turn_runs``' crash sweep. With the claiming
    pid recorded, ``jobs.sweep_orphaned_jobs`` can fail rows whose claimant is
    gone (mirrors ``recovery.sweep_crashed_turns``).
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
    if "pid" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN pid INTEGER")


_MIGRATIONS: list[Callable[[sqlite3.Connection], None]] = [
    _migrate_v1_inbox_cursor,
    _migrate_v2_runtime_state,
    _migrate_v3_turn_runs,
    _migrate_v4_role_proposals,
    _migrate_v5_federation,
    _migrate_v6_memory_estates,
    _migrate_v7_gateway_lock_acquired_ts,
    _migrate_v8_business_grade,
    _migrate_v9_business_grade_v12,
    _migrate_v10_organism,
    _migrate_v11_llm_settings,
    _migrate_v12_vitals_snapshots,
    _migrate_v13_task_verify_cmd,
    _migrate_v14_artifacts,
    _migrate_v15_turn_tier,
    _migrate_v16_economy,
    _migrate_v17_sleep_log,
    _migrate_v18_briefings,
    _migrate_v19_llm_provider_keys,
    _migrate_v20_jobs_pid,
]
SCHEMA_VERSION = len(_MIGRATIONS)  # bump implicitly when you append to the list


def init_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        cur_v = conn.execute("PRAGMA user_version").fetchone()[0]
        for i in range(cur_v, SCHEMA_VERSION):
            _MIGRATIONS[i](conn)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()


def ensure_migrated(path: Path) -> bool:
    """Apply any unapplied migrations to an *existing* DB.

    The CLI and dashboard call this on load so a company created by an older
    version gains new tables/columns the first time a newer version touches
    it — previously migrations only ran at `ai-organism init`, so upgraded
    installs crashed on features that queried post-upgrade tables. A missing
    DB is left alone (that's `init`'s job). Returns True when a migration ran.
    """
    if not path.exists():
        return False
    with sqlite3.connect(path) as conn:
        v = conn.execute("PRAGMA user_version").fetchone()[0]
    if v >= SCHEMA_VERSION:
        return False
    init_db(path)
    return True


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    # Wait (rather than fail immediately) when another writer holds the lock.
    # Keeps BEGIN IMMEDIATE writers (audit chain, gateway lock, transactions)
    # from raising "database is locked" under cross-process contention.
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        yield conn
    finally:
        conn.close()

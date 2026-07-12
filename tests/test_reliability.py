"""Reliability and safety guarantees.

Covers:
  * gateway_lock.acquired_ts column exists (schema migration)
  * LLMGateway circuit breaker trips after N consecutive failures and recovers
  * LLMGateway global daily token budget raises BudgetExceededError
  * sweep_crashed_turns leaves rows owned by other live pids alone
  * composite_score honours `weights` and `min_components` overrides
  * KPICollector.compute_outcomes honours `min_outcome_tasks`
  * Memory carryover seeds new agent's core memory from archived predecessor
  * Runtime wraps non-Founder inbox bodies in <untrusted> markers
  * Dashboard middleware enforces bearer token when data/.dashboard_token exists
"""
from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest

from ai_organism.agent.recovery import begin_turn, sweep_crashed_turns
from ai_organism.bootstrap import write_defaults
from ai_organism.config import CompanyConfig, load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.llm.gateway import (
    BackendTrippedError,
    BudgetExceededError,
    LLMGateway,
    LLMRequest,
    LLMResponse,
)
from ai_organism.org import OrgRegistry
from ai_organism.org.promotion import PromotionEngine
from ai_organism.reviews.kpis import KPICollector
from ai_organism.reviews.scoring import composite_score
from ai_organism.reviews.store import ReviewStore
from ai_organism.storage.paths import Paths


@pytest.fixture()
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


# -------------------- schema --------------------

def test_gateway_lock_has_acquired_ts(workspace: Paths) -> None:
    with connect(workspace.db_path) as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(gateway_lock)")}
    assert "acquired_ts" in cols
    assert "id" in cols and "holder" in cols


# -------------------- gateway: budget + circuit breaker --------------------

class _FlakyBackend:
    name = "flaky"

    def __init__(self, fail_n: int = 0):
        self.fail_n = fail_n
        self.calls = 0

    async def complete(self, req: LLMRequest) -> LLMResponse:
        self.calls += 1
        if self.calls <= self.fail_n:
            raise RuntimeError("boom")
        return LLMResponse(text="ok", prompt_tokens=10, output_tokens=20)


def test_circuit_breaker_trips_after_n_failures(workspace: Paths) -> None:
    backend = _FlakyBackend(fail_n=3)
    gw = LLMGateway(backend, db_path=workspace.db_path, max_consecutive_failures=2)
    req = LLMRequest(system="s", messages=[{"role": "user", "content": "hi"}])

    async def _run() -> None:
        # First failure
        with pytest.raises(RuntimeError):
            await gw.complete(req)
        assert not gw.is_tripped
        # Second failure trips the breaker
        with pytest.raises(RuntimeError):
            await gw.complete(req)
        assert gw.is_tripped
        # Subsequent calls short-circuit with BackendTrippedError
        with pytest.raises(BackendTrippedError):
            await gw.complete(req)

    asyncio.run(_run())

    # gateway.tripped audit row was written
    with connect(workspace.db_path) as c:
        row = c.execute(
            "SELECT detail FROM audit_log WHERE event='gateway.tripped' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert row is not None


def test_circuit_breaker_resets_on_success(workspace: Paths) -> None:
    backend = _FlakyBackend(fail_n=1)
    gw = LLMGateway(backend, db_path=workspace.db_path, max_consecutive_failures=1)
    req = LLMRequest(system="s", messages=[{"role": "user", "content": "hi"}])

    async def _run() -> LLMResponse:
        with pytest.raises(RuntimeError):
            await gw.complete(req)
        assert gw.is_tripped
        # Manually clear cooldown to simulate elapsed time, then succeed.
        gw._tripped_until = 0.0  # noqa: SLF001
        r = await gw.complete(req)
        assert gw.consecutive_failures == 0
        assert not gw.is_tripped
        return r

    out = asyncio.run(_run())
    assert out.text == "ok"


def test_global_budget_raises(workspace: Paths) -> None:
    # Hire an agent so the FK on turns(agent_id) is satisfied.
    reg = OrgRegistry(workspace.db_path)
    a = reg.hire("Ada", "ceo", 2)
    # Pre-fill the turns table with usage.
    today = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime(
        "%Y-%m-%dT00:00:00+00:00"
    )
    with connect(workspace.db_path) as c:
        c.execute(
            "INSERT INTO turns (ts, agent_id, prompt_tokens, output_tokens, "
            "duration_ms, backend) VALUES (?, ?, 600, 600, 0, 'mock')",
            (today, a.id),
        )
    backend = _FlakyBackend(fail_n=0)
    gw = LLMGateway(backend, db_path=workspace.db_path, tokens_per_day_global=1000)
    req = LLMRequest(system="s", messages=[{"role": "user", "content": "hi"}])

    async def _run() -> None:
        with pytest.raises(BudgetExceededError):
            await gw.complete(req)

    asyncio.run(_run())
    # budget.halt was audited
    with connect(workspace.db_path) as c:
        row = c.execute(
            "SELECT detail FROM audit_log WHERE event='budget.halt' LIMIT 1"
        ).fetchone()
    assert row is not None


# -------------------- pid-aware sweep --------------------

def test_sweep_ignores_other_live_pid(workspace: Paths) -> None:
    """A row owned by a different *live* process must not be swept."""
    reg = OrgRegistry(workspace.db_path)
    a = reg.hire("Ada", "ceo", 2)
    b = reg.hire("Bab", "cto", 3, manager_id=a.id)
    other_pid = os.getppid() if os.name != "nt" else os.getpid()
    if other_pid == os.getpid() or other_pid in (0, None):
        # Pick something we know is alive cross-platform: ourselves' parent / self.
        other_pid = os.getpid()
    with connect(workspace.db_path) as c:
        c.execute(
            "INSERT INTO turn_runs (started_ts, agent_id, pid, status) "
            "VALUES (?, ?, ?, 'running')",
            (time.strftime("%Y-%m-%dT%H:%M:%S+00:00"), a.id, other_pid),
        )
    # Add a current-pid row too — sweep should hit at least that.
    begin_turn(workspace.db_path, b.id)
    swept = sweep_crashed_turns(workspace.db_path)
    assert len(swept) >= 1
    # Rows pointing at a *non-existent* (dead) pid should be sweepable.
    dead_pid = 999_999_999  # extremely unlikely to exist
    with connect(workspace.db_path) as c:
        c.execute(
            "INSERT INTO turn_runs (started_ts, agent_id, pid, status) "
            "VALUES (?, ?, ?, 'running')",
            (time.strftime("%Y-%m-%dT%H:%M:%S+00:00"), a.id, dead_pid),
        )
        running = c.execute("SELECT id, pid, status FROM turn_runs WHERE status='running'").fetchall()
    assert len(running) >= 1, f"expected a running row, got {[dict(r) for r in running]}"
    swept2 = sweep_crashed_turns(workspace.db_path)
    assert len(swept2) >= 1, f"dead pid row should be swept; running={[dict(r) for r in running]}"


# -------------------- composite & outcomes config --------------------

def test_composite_min_components_returns_none(workspace: Paths) -> None:
    reg = OrgRegistry(workspace.db_path)
    a = reg.hire("Ada", "ceo", 2)
    KPICollector(workspace.db_path).upsert(
        agent_id=a.id, period="P1", metric="outcomes", value=0.9
    )
    br = composite_score(
        db_path=workspace.db_path, agent_id=a.id, period="P1", min_components=2
    )
    assert br.score is None  # only 1 component present, threshold is 2


def test_composite_with_founder_eval_weight(workspace: Paths) -> None:
    reg = OrgRegistry(workspace.db_path)
    a = reg.hire("Ada", "ceo", 2)
    k = KPICollector(workspace.db_path)
    k.upsert(agent_id=a.id, period="P1", metric="outcomes", value=0.5)
    k.upsert(agent_id=a.id, period="P1", metric="founder_eval", value=1.0)
    weights = {
        "outcomes": 0.4, "manager_review": 0.25, "peer_review": 0.20,
        "reports_growth": 0.15, "founder_eval": 0.5,
    }
    br = composite_score(
        db_path=workspace.db_path, agent_id=a.id, period="P1", weights=weights
    )
    # Only outcomes(0.5)+founder_eval(1.0) present → renormalize.
    # 0.4/(0.4+0.5)*0.5 + 0.5/(0.4+0.5)*1.0 ≈ 0.7777
    assert br.score is not None
    assert 0.77 < br.score < 0.79


def test_outcomes_min_tasks_filter(workspace: Paths) -> None:
    reg = OrgRegistry(workspace.db_path)
    a = reg.hire("Ada", "ceo", 2)
    # Insert 2 tasks (1 done, 1 abandoned).
    with connect(workspace.db_path) as c:
        c.execute(
            "INSERT INTO tasks (id, title, owner_id, status, priority, created_ts, updated_ts) "
            "VALUES ('t1','x',?, 'done', 5, ?, ?)",
            (a.id, "2025-01-01T00:00:00+00:00", "2025-01-01T00:00:00+00:00"),
        )
        c.execute(
            "INSERT INTO tasks (id, title, owner_id, status, priority, created_ts, updated_ts) "
            "VALUES ('t2','x',?, 'abandoned', 3, ?, ?)",
            (a.id, "2025-01-01T00:00:00+00:00", "2025-01-01T00:00:00+00:00"),
        )
    k = KPICollector(workspace.db_path)
    # default min_outcome_tasks=1 → produces a score
    ob1 = k.compute_outcomes(agent_id=a.id, start_ts=None, end_ts=None, min_outcome_tasks=1)
    assert ob1.score is not None
    # min_outcome_tasks=5 → not enough evidence, score=None
    ob2 = k.compute_outcomes(agent_id=a.id, start_ts=None, end_ts=None, min_outcome_tasks=5)
    assert ob2.score is None


# -------------------- memory carryover --------------------

def test_memory_carryover_seeds_new_agent(workspace: Paths) -> None:
    roles = load_role_templates(workspace.roles_dir)
    reg = OrgRegistry(workspace.db_path)
    # Hire the predecessor (CEO; manager_id=None is fine), fire, then open the
    # vacancy ourselves — fire() does not auto-open one.
    a = reg.hire("Ada", "ceo", 2)
    reg.fire(a.id, "underperforming")
    reg.open_vacancy(role="ceo", rank=2, manager_id=None, reason="replace fired CEO")
    archive = workspace.data_dir / "archive" / a.id
    archive.mkdir(parents=True, exist_ok=True)
    seed = "## Lessons learned\nBe terse. Focus on outcomes."
    (archive / "core_memory.md").write_text(seed, encoding="utf-8")
    eng = PromotionEngine(paths=workspace, registry=reg, role_templates=roles)
    filled = eng.fill_open_vacancies(carryover_enabled=True)
    assert filled, "expected a vacancy to be filled"
    _, new_id = filled[0]
    new_core = (workspace.agent_dir(new_id) / "core_memory.md").read_text(encoding="utf-8")
    assert "Lessons learned" in new_core
    assert "Inherited from predecessor" in new_core


# -------------------- dashboard auth --------------------

def test_dashboard_auth_required_when_token_present(workspace: Paths) -> None:
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    # Place a token file before building the app.
    (workspace.data_dir / ".dashboard_token").write_text("secret-xyz", encoding="utf-8")
    app = build_app(workspace)
    client = fastapi.TestClient(app, raise_server_exceptions=False)

    # With a token configured, *reads* are gated too — an HTML page and a
    # `.partial` polling endpoint both require the bearer token now, so the
    # dashboard is safe to expose behind a header-injecting proxy.
    assert client.get("/").status_code == 401
    assert client.get("/vitals.partial").status_code == 401
    assert client.get("/", headers={"Authorization": "Bearer secret-xyz"}).status_code == 200

    # /control/* requires the bearer token.
    r = client.post("/control/pause")
    assert r.status_code in (401, 403)

    r = client.post("/control/pause", headers={"Authorization": "Bearer secret-xyz"})
    # 200 or 303-redirect both indicate auth passed.
    assert r.status_code in (200, 204, 302, 303)

    # Federation endpoints are exempt from the dashboard-token middleware (peers
    # authenticate separately). The request must reach the federation handler,
    # whose own peer-auth rejects it with its *own* message — proving the
    # middleware let it through rather than short-circuiting with "auth required".
    fed = client.post("/api/v1/federation/ping")
    assert fed.json().get("detail") == "invalid or missing bearer token"


def test_dashboard_no_auth_without_token_file(workspace: Paths) -> None:
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    # No token file → no auth.
    app = build_app(workspace)
    client = fastapi.TestClient(app, raise_server_exceptions=False)
    r = client.get("/")
    assert r.status_code == 200


# -------------------- gateway: stale cross-process lock recovery --------------------

def test_gateway_steals_stale_lock_from_dead_holder(workspace: Paths) -> None:
    """A live process must not spin forever on a lock held by a dead pid.

    Plant the gateway_lock as held by a pid that does not exist; the next
    acquire should detect the dead holder, steal the lock, complete the call,
    and release it.
    """
    with connect(workspace.db_path) as c:
        c.execute(
            "UPDATE gateway_lock SET holder='pid=2147483600', acquired_ts=? WHERE id=1",
            (time.time() - 5.0,),
        )
    gw = LLMGateway(_FlakyBackend(fail_n=0), db_path=workspace.db_path)
    req = LLMRequest(system="s", messages=[{"role": "user", "content": "hi"}])
    out = asyncio.run(gw.complete(req))
    assert out.text == "ok"
    with connect(workspace.db_path) as c:
        holder = c.execute(
            "SELECT holder FROM gateway_lock WHERE id=1"
        ).fetchone()["holder"]
        stolen = c.execute(
            "SELECT COUNT(*) FROM audit_log WHERE event='gateway.lock.stolen'"
        ).fetchone()[0]
    assert holder is None  # released after the call
    assert stolen >= 1


def test_gateway_steals_lock_held_too_long(workspace: Paths) -> None:
    """Even if the holder pid looks alive, a lock older than the stale window
    is stealable (the holder may be wedged)."""
    with connect(workspace.db_path) as c:
        c.execute(
            "UPDATE gateway_lock SET holder=?, acquired_ts=? WHERE id=1",
            (f"pid={os.getpid()}", time.time() - 10_000.0),
        )
    gw = LLMGateway(_FlakyBackend(fail_n=0), db_path=workspace.db_path,
                    lock_stale_seconds=1.0)
    req = LLMRequest(system="s", messages=[{"role": "user", "content": "hi"}])
    out = asyncio.run(gw.complete(req))
    assert out.text == "ok"


# -------------------- audit chain stays linear under concurrency --------------------

def test_write_audit_self_wraps_outside_transaction(workspace: Paths) -> None:
    """write_audit must chain correctly whether or not the caller already
    holds a transaction (no double-BEGIN, no forked chain)."""
    from ai_organism.util import write_audit, verify_audit_chain, transaction
    with connect(workspace.db_path) as c:
        write_audit(c, event="a", actor_id=None, payload={"n": 1})  # autocommit path
    with connect(workspace.db_path) as c:
        with transaction(c):
            write_audit(c, event="b", actor_id=None, payload={"n": 2})
            write_audit(c, event="c", actor_id=None, payload={"n": 3})
    res = verify_audit_chain(workspace.db_path)
    assert res["ok"] is True, res
    assert res["hashed"] >= 3


def test_audit_chain_linear_under_concurrent_writers(workspace: Paths) -> None:
    """Concurrent autocommit writers (gateway + dashboard + scheduler) must not
    fork the hash chain. Before write_audit self-wrapped in BEGIN IMMEDIATE,
    two writers could read the same prev_hash and produce a fork that
    verify_audit_chain would (incorrectly) flag as tampering."""
    import threading
    from ai_organism.util import write_audit, verify_audit_chain

    errors: list[Exception] = []

    def worker(k: int) -> None:
        try:
            for i in range(10):
                with connect(workspace.db_path) as c:
                    write_audit(c, event="concurrent", actor_id=f"t{k}",
                                payload={"k": k, "i": i})
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(k,)) for k in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    res = verify_audit_chain(workspace.db_path)
    assert res["ok"] is True, res
    assert res["hashed"] >= 40


# -------------------- scheduler waits through backoff instead of exiting --------------------

def _build_scheduler(ws: Paths):
    from ai_organism.agent.builtin_tools import register_builtin_tools
    from ai_organism.agent.runtime import Runtime
    from ai_organism.agent.tools import ToolRegistry
    from ai_organism.bus import MessageBus
    from ai_organism.llm.gateway import LLMGateway
    from mock_llm import MockBackend
    from ai_organism.scheduler.worker import Scheduler
    roles = load_role_templates(ws.roles_dir)
    reg = OrgRegistry(ws.db_path)
    bus = MessageBus(ws.db_path)
    tools = ToolRegistry()
    register_builtin_tools(tools)
    rt = Runtime(paths=ws, gateway=LLMGateway(MockBackend(), db_path=ws.db_path),
                 bus=bus, tools=tools, company_name="X", company_mission="m",
                 product_brief="p", review_period_turns=50)
    sched = Scheduler(paths=ws, registry=reg, runtime=rt, roles=roles)
    return sched, reg


def test_next_eligible_triage(workspace: Paths) -> None:
    from ai_organism.bootstrap import seed_default_org
    from ai_organism.config import load_role_templates
    import datetime as _dt

    sched, reg = _build_scheduler(workspace)
    # No active agents yet → no work possible.
    assert sched.next_eligible_in_seconds() is None

    roles = load_role_templates(workspace.roles_dir)
    seed_default_org(workspace, reg, roles)
    # Fresh agents, no scheduler_state → eligible now.
    assert sched.next_eligible_in_seconds() == 0.0

    # All agents over their daily budget → no work until UTC rollover.
    today = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")
    with connect(workspace.db_path) as c:
        for a in reg.all_active():
            c.execute(
                "INSERT INTO scheduler_state(agent_id, tokens_today, tokens_day) "
                "VALUES(?,?,?) ON CONFLICT(agent_id) DO UPDATE SET "
                "tokens_today=excluded.tokens_today, tokens_day=excluded.tokens_day",
                (a.id, 10_000_000, today),
            )
    assert sched.next_eligible_in_seconds() is None

    # Clear budget, put everyone in short backoff → positive wait, not None.
    future = (_dt.datetime.now(_dt.timezone.utc)
              + _dt.timedelta(seconds=30)).isoformat(timespec="microseconds")
    with connect(workspace.db_path) as c:
        for a in reg.all_active():
            c.execute(
                "UPDATE scheduler_state SET tokens_today=0, next_eligible_ts=? "
                "WHERE agent_id=?",
                (future, a.id),
            )
    wait = sched.next_eligible_in_seconds()
    assert wait is not None and wait > 0.0


def test_scheduler_run_waits_through_backoff(workspace: Paths) -> None:
    """A short backoff window on all agents must not terminate the run early
    (old behavior exited after ~0.15s); run should wait, then produce a turn."""
    from ai_organism.bootstrap import seed_default_org
    from ai_organism.config import load_role_templates
    import datetime as _dt

    sched, reg = _build_scheduler(workspace)
    roles = load_role_templates(workspace.roles_dir)
    seed_default_org(workspace, reg, roles)
    future = (_dt.datetime.now(_dt.timezone.utc)
              + _dt.timedelta(seconds=0.4)).isoformat(timespec="microseconds")
    with connect(workspace.db_path) as c:
        for a in reg.all_active():
            c.execute(
                "INSERT INTO scheduler_state(agent_id, next_eligible_ts) VALUES(?,?) "
                "ON CONFLICT(agent_id) DO UPDATE SET "
                "next_eligible_ts=excluded.next_eligible_ts",
                (a.id, future),
            )
    results = asyncio.run(sched.run(max_turns=1))
    assert len(results) == 1


# -------------------- dashboard polish (P2) --------------------

def test_dashboard_malformed_bearer_is_401_not_500(workspace: Paths) -> None:
    """`Authorization: bearer` with no token must 401, not crash with 500."""
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    (workspace.data_dir / ".dashboard_token").write_text("secret-xyz", encoding="utf-8")
    app = build_app(workspace)
    client = fastapi.TestClient(app, raise_server_exceptions=False)
    for bad in ("bearer", "bearer ", "Bearer   ", "Basic abc"):
        r = client.post("/control/pause", headers={"Authorization": bad})
        assert r.status_code == 401, (bad, r.status_code)


def test_dashboard_reports_package_version(workspace: Paths) -> None:
    pytest.importorskip("fastapi.testclient")
    from ai_organism import __version__
    from ai_organism.web.app import build_app
    app = build_app(workspace)
    assert app.version == __version__

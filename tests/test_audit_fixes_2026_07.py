"""Regression tests for the 2026-07-09 full-app audit fixes.

  1. Cross-origin writes are rejected (the dashboard runs unauthenticated on
     localhost and every control is a form POST, so a hostile page could
     otherwise repoint /control/llm at its own base_url and collect the
     saved API key on the next hot-reload).
  2. Deciding a parked tool call notifies the agent, so idle-skip scheduling
     can't strand an approved call and the agent gets the exact args to
     re-issue.
  3. The habitat page reports a token saved in the company DB (not just the
     env var), and never hands the secret to a template.
  4. Background jobs claimed by a worker that died are swept to 'failed'
     instead of polling 'running' forever.
  5. Settings builds <option>s with DOM APIs — a provider's /models response
     is untrusted (base_url is founder-settable) and must not become markup.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.config import load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.org import OrgRegistry
from ai_organism.storage.paths import Paths


@pytest.fixture()
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _seeded(workspace: Paths) -> dict[str, str]:
    reg = OrgRegistry(workspace.db_path)
    roles = load_role_templates(workspace.roles_dir)
    return seed_default_org(workspace, reg, roles)


def _client(workspace: Paths):
    fastapi = pytest.importorskip("fastapi.testclient")
    from ai_organism.web.app import build_app
    return fastapi.TestClient(build_app(workspace), raise_server_exceptions=False)


# ---------------------------------------------------------------- 1. CSRF ---

def test_cross_origin_post_is_rejected(workspace: Paths) -> None:
    """A POST carrying a foreign Origin never reaches the handler."""
    client = _client(workspace)
    r = client.post(
        "/control/llm",
        data={"provider": "mock", "model": "", "base_url": "", "api_key": ""},
        headers={"Origin": "https://evil.example"},
        follow_redirects=False,
    )
    assert r.status_code == 403
    assert "cross-origin" in r.json()["detail"]
    # ...and nothing was written.
    with connect(workspace.db_path) as c:
        assert c.execute("SELECT COUNT(*) FROM llm_settings").fetchone()[0] == 0


def test_null_origin_post_is_rejected(workspace: Paths) -> None:
    """Sandboxed iframes / data: URLs send Origin: null — also refused."""
    client = _client(workspace)
    r = client.post("/control/pause", headers={"Origin": "null"},
                    follow_redirects=False)
    assert r.status_code == 403


def test_same_origin_post_is_allowed(workspace: Paths) -> None:
    """The dashboard's own forms (Origin == Host) still work."""
    client = _client(workspace)
    r = client.post(
        "/control/pause",
        headers={"Origin": "http://testserver", "Host": "testserver"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    from ai_organism.control import ControlState
    assert ControlState(workspace.db_path).is_paused()


def test_originless_post_is_allowed(workspace: Paths) -> None:
    """curl / the CLI / server-to-server clients send no Origin."""
    client = _client(workspace)
    r = client.post("/control/pause", follow_redirects=False)
    assert r.status_code == 303


def test_get_requests_are_never_blocked(workspace: Paths) -> None:
    client = _client(workspace)
    r = client.get("/", headers={"Origin": "https://evil.example"})
    assert r.status_code == 200


def test_federation_is_exempt_from_origin_guard(workspace: Paths) -> None:
    """Peers authenticate themselves; a forwarded Origin must not lock them out."""
    client = _client(workspace)
    r = client.post("/api/v1/federation/ping",
                    headers={"Origin": "https://peer.example"})
    # Reaches the handler, which refuses on *auth* (401), not on origin (403).
    assert r.status_code == 401


# ------------------------------------------------------- 2. HITL decisions ---

def _park_approval(workspace: Paths, agent_id: str, args: dict) -> int:
    from ai_organism.util import now_iso
    args_json = json.dumps(args, sort_keys=True, separators=(",", ":"))
    with connect(workspace.db_path) as c:
        cur = c.execute(
            "INSERT INTO tool_approvals (ts, agent_id, tool, args_json, status) "
            "VALUES (?, ?, 'shell.exec', ?, 'pending')",
            (now_iso(), agent_id, args_json),
        )
        return int(cur.lastrowid)


def _inbox(workspace: Paths, agent_id: str) -> list[dict]:
    with connect(workspace.db_path) as c:
        rows = c.execute(
            "SELECT kind, subject, body FROM messages WHERE recipient_id=? "
            "ORDER BY id", (agent_id,)).fetchall()
    return [dict(r) for r in rows]


def test_approving_notifies_agent_with_verbatim_args(workspace: Paths) -> None:
    """The agent must learn it was approved — and with which exact args.

    Idle-skip scheduling never runs an agent with no unread mail and no open
    tasks, so without this message an approved push would sit forever; and the
    approved row only matches a re-issue whose args hash identically.
    """
    ids = _seeded(workspace)
    ada = ids["Ada"]
    args = {"cmd": "pytest -q"}
    aid = _park_approval(workspace, ada, args)

    client = _client(workspace)
    r = client.post("/control/approval/decide",
                    data={"approval_id": aid, "decision": "approved", "note": ""},
                    follow_redirects=False)
    assert r.status_code == 303

    msgs = _inbox(workspace, ada)
    assert len(msgs) == 1
    m = msgs[0]
    assert m["kind"] == "system"
    assert f"#{aid}" in m["subject"] and "approved" in m["subject"]
    # The exact canonical args are quoted so a re-issue hashes identically.
    assert '{"cmd":"pytest -q"}' in m["body"]
    assert "GRANTED" in m["body"]


def test_decision_accepts_imperative_aliases(workspace: Paths) -> None:
    """approve/deny (the CLI verbs) must work as decision values too."""
    ids = _seeded(workspace)
    ada = ids["Ada"]
    aid = _park_approval(workspace, ada, {"cmd": "ls"})
    r = _client(workspace).post(
        "/control/approval/decide",
        data={"approval_id": aid, "decision": "approve", "note": ""},
        follow_redirects=False)
    assert r.status_code == 303
    with connect(workspace.db_path) as c:
        row = c.execute("SELECT status FROM tool_approvals WHERE id=?",
                        (aid,)).fetchone()
    assert row["status"] == "approved"


def test_new_request_supersedes_stale_pending_for_same_tool(workspace: Paths) -> None:
    """An agent that re-parks the same tool with different args changed its
    mind; the older pending row would never be re-issued and used to sit in
    the Founder's queue forever (a real run showed 4 pendings for one job)."""
    from ai_organism.agent.hitl import check_or_park
    ids = _seeded(workspace)
    ada = ids["Ada"]

    st1, aid1 = check_or_park(db_path=workspace.db_path, bus=None,
                              agent_id=ada, tool="pr.open",
                              args={"title": "draft"})
    st2, aid2 = check_or_park(db_path=workspace.db_path, bus=None,
                              agent_id=ada, tool="pr.open",
                              args={"title": "final", "branch": "aiorg/x"})
    assert st1 == st2 == "queued" and aid1 != aid2
    with connect(workspace.db_path) as c:
        s1 = c.execute("SELECT status FROM tool_approvals WHERE id=?", (aid1,)).fetchone()["status"]
        s2 = c.execute("SELECT status FROM tool_approvals WHERE id=?", (aid2,)).fetchone()["status"]
        n_pending = c.execute("SELECT COUNT(*) AS n FROM tool_approvals "
                              "WHERE status='pending'").fetchone()["n"]
    assert s1 == "superseded"
    assert s2 == "pending"
    assert n_pending == 1

    # Same args re-parked → the existing pending row is reused, not superseded.
    st3, aid3 = check_or_park(db_path=workspace.db_path, bus=None,
                              agent_id=ada, tool="pr.open",
                              args={"title": "final", "branch": "aiorg/x"})
    assert st3 == "queued" and aid3 == aid2

    # A different agent's pending request for the same tool is untouched.
    hopper = ids["Hopper"]
    check_or_park(db_path=workspace.db_path, bus=None, agent_id=hopper,
                  tool="pr.open", args={"title": "mine"})
    with connect(workspace.db_path) as c:
        s2 = c.execute("SELECT status FROM tool_approvals WHERE id=?", (aid2,)).fetchone()["status"]
    assert s2 == "pending"


def test_denying_notifies_agent_with_the_note(workspace: Paths) -> None:
    ids = _seeded(workspace)
    ada = ids["Ada"]
    aid = _park_approval(workspace, ada, {"cmd": "rm -rf /"})

    client = _client(workspace)
    client.post("/control/approval/decide",
                data={"approval_id": aid, "decision": "denied",
                      "note": "far too broad"},
                follow_redirects=False)

    msgs = _inbox(workspace, ada)
    assert len(msgs) == 1
    assert "DENIED" in msgs[0]["body"]
    assert "far too broad" in msgs[0]["body"]
    assert "Do not retry" in msgs[0]["body"]


def test_deciding_twice_notifies_once(workspace: Paths) -> None:
    """A second submit is a no-op: no duplicate message, no second audit row."""
    ids = _seeded(workspace)
    ada = ids["Ada"]
    aid = _park_approval(workspace, ada, {"cmd": "ls"})

    client = _client(workspace)
    for _ in range(2):
        client.post("/control/approval/decide",
                    data={"approval_id": aid, "decision": "approved", "note": ""},
                    follow_redirects=False)

    assert len(_inbox(workspace, ada)) == 1
    with connect(workspace.db_path) as c:
        n = c.execute(
            "SELECT COUNT(*) FROM audit_log WHERE event='approval.approved'"
        ).fetchone()[0]
    assert n == 1


def test_notified_agent_becomes_schedulable(workspace: Paths) -> None:
    """The point of the message: idle-skip no longer strands the agent."""
    from ai_organism.agent.hitl import notify_decision
    from ai_organism.bus import MessageBus
    ids = _seeded(workspace)
    ada = ids["Ada"]

    bus = MessageBus(workspace.db_path)

    def unread() -> int:
        with connect(workspace.db_path) as c:
            return c.execute(
                "SELECT COUNT(*) FROM messages m LEFT JOIN scheduler_state s "
                "ON s.agent_id = m.recipient_id WHERE m.recipient_id=? "
                "AND m.id > COALESCE(s.last_seen_message_id, 0)", (ada,),
            ).fetchone()[0]

    assert unread() == 0          # idle: pick_next would skip it
    notify_decision(bus=bus, agent_id=ada, approval_id=7, tool="repo.push",
                    decision="approved", args_json='{"branch":"aiorg/x"}')
    assert unread() == 1          # has mail → eligible again


def test_notify_decision_never_raises(workspace: Paths) -> None:
    """A broken bus must not undo a recorded decision."""
    from ai_organism.agent.hitl import notify_decision

    class _Boom:
        def send(self, **_):
            raise RuntimeError("bus down")

    notify_decision(bus=_Boom(), agent_id="a", approval_id=1, tool="t",
                    decision="approved")  # must not propagate


# ----------------------------------------------------- 3. Habitat token UI ---

def _enable_habitat(workspace: Paths) -> None:
    import yaml
    data = yaml.safe_load(workspace.company_yaml.read_text(encoding="utf-8")) or {}
    data["habitat"] = {"enabled": True,
                       "remote": "https://github.com/acme/widgets.git",
                       "github_repo": "acme/widgets"}
    workspace.company_yaml.write_text(yaml.safe_dump(data, sort_keys=False),
                                      encoding="utf-8")


def test_habitat_reports_token_saved_in_the_database(workspace: Paths,
                                                     monkeypatch) -> None:
    """Saving the token in Settings used to still render 'token ✗'."""
    import ai_organism.llm.settings as s
    monkeypatch.setattr(s, "_keyring", lambda: None)  # force the DB path
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    _enable_habitat(workspace)

    from ai_organism.agent.repo_tools import GITHUB_TOKEN_PROVIDER
    s.save_provider_key(workspace.db_path, provider=GITHUB_TOKEN_PROVIDER,
                        api_key="ghp_secret_value", updated_by="founder")

    body = _client(workspace).get("/habitat").text
    assert "token ✓" in body
    assert "token ✗" not in body


def test_habitat_page_never_renders_the_token(workspace: Paths, monkeypatch) -> None:
    import ai_organism.llm.settings as s
    monkeypatch.setattr(s, "_keyring", lambda: None)
    _enable_habitat(workspace)
    from ai_organism.agent.repo_tools import GITHUB_TOKEN_PROVIDER
    s.save_provider_key(workspace.db_path, provider=GITHUB_TOKEN_PROVIDER,
                        api_key="ghp_secret_value", updated_by="founder")

    body = _client(workspace).get("/habitat").text
    assert "ghp_secret_value" not in body


def test_habitat_falls_back_to_env_token(workspace: Paths, monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "from-env")
    _enable_habitat(workspace)
    body = _client(workspace).get("/habitat").text
    assert "token ✓" in body


def test_habitat_reports_missing_token(workspace: Paths, monkeypatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    _enable_habitat(workspace)
    body = _client(workspace).get("/habitat").text
    assert "token ✗" in body


# ------------------------------------------------------ 4. Orphaned jobs ----

def test_sweep_fails_jobs_whose_worker_died(workspace: Paths) -> None:
    ids = _seeded(workspace)
    ada = ids["Ada"]
    from ai_organism.jobs import JobsRegistry
    jr = JobsRegistry(workspace.db_path)
    jid = jr.enqueue(agent_id=ada, tool="shell.exec", args={"cmd": "sleep 999"})

    claimed = jr.claim_next()
    assert claimed is not None and claimed.id == jid
    assert jr.get(jid).status == "running"

    # Pretend a *different*, now-dead process claimed it.
    with connect(workspace.db_path) as c:
        c.execute("UPDATE jobs SET pid=? WHERE id=?", (0x7FFFFFFE, jid))

    assert jr.sweep_orphaned() == [jid]
    job = jr.get(jid)
    assert job.status == "failed"
    assert "swept on restart" in job.result["output"]
    assert job.finished_ts


def test_sweep_reclaims_jobs_from_this_pid(workspace: Paths) -> None:
    """Our own pid on a 'running' row means the previous run with it crashed."""
    ids = _seeded(workspace)
    from ai_organism.jobs import JobsRegistry
    jr = JobsRegistry(workspace.db_path)
    jid = jr.enqueue(agent_id=ids["Ada"], tool="shell.exec", args={})
    jr.claim_next()                       # records os.getpid()
    assert jr.sweep_orphaned() == [jid]


def test_sweep_spares_jobs_held_by_a_live_peer(workspace: Paths) -> None:
    """Two concurrent workers must not reap each other's in-flight jobs."""
    ids = _seeded(workspace)
    from ai_organism.jobs import JobsRegistry
    jr = JobsRegistry(workspace.db_path)
    jid = jr.enqueue(agent_id=ids["Ada"], tool="shell.exec", args={})
    jr.claim_next()

    # A live pid that is not us: the parent of this process is alive, but any
    # live-and-not-me pid works. Patch _pid_alive so the test is deterministic.
    import ai_organism.agent.recovery as rec
    with connect(workspace.db_path) as c:
        c.execute("UPDATE jobs SET pid=? WHERE id=?", (os.getpid() + 1, jid))

    real = rec._pid_alive
    rec._pid_alive = lambda pid: True
    try:
        assert jr.sweep_orphaned() == []
    finally:
        rec._pid_alive = real
    assert jr.get(jid).status == "running"


def test_sweep_leaves_pending_and_finished_jobs_alone(workspace: Paths) -> None:
    ids = _seeded(workspace)
    from ai_organism.jobs import JobsRegistry
    jr = JobsRegistry(workspace.db_path)
    pending = jr.enqueue(agent_id=ids["Ada"], tool="shell.exec", args={})
    done = jr.enqueue(agent_id=ids["Ada"], tool="shell.exec", args={})
    jr.claim_next()  # claims `pending` (oldest) — finish it
    jr.finish(pending, ok=True, output="fine")

    assert jr.sweep_orphaned() == []
    assert jr.get(pending).status == "done"
    assert jr.get(done).status == "pending"


def test_scheduler_startup_sweeps_orphaned_jobs(workspace: Paths) -> None:
    """The sweep is wired into Scheduler.__init__, next to the turn sweep."""
    ids = _seeded(workspace)
    from ai_organism.jobs import JobsRegistry
    jr = JobsRegistry(workspace.db_path)
    jid = jr.enqueue(agent_id=ids["Ada"], tool="shell.exec", args={})
    jr.claim_next()

    from ai_organism.agent.runtime import Runtime
    from ai_organism.bus import MessageBus
    from ai_organism.agent.tools import ToolRegistry
    from ai_organism.llm import build_gateway
    from ai_organism.scheduler.worker import Scheduler

    reg = OrgRegistry(workspace.db_path)
    roles = load_role_templates(workspace.roles_dir)
    gw = build_gateway("mock", db_path=workspace.db_path)
    runtime = Runtime(paths=workspace, gateway=gw,
                      bus=MessageBus(workspace.db_path), tools=ToolRegistry(),
                      company_name="X", company_mission="Y", product_brief="Z")
    Scheduler(paths=workspace, registry=reg, runtime=runtime, roles=roles)

    assert jr.get(jid).status == "failed"


# --------------------------------------------------------------- 5. XSS -----

_SETTINGS_HTML = (
    Path(__file__).resolve().parents[1]
    / "ai_organism" / "web" / "templates" / "settings.html"
)


def test_settings_builds_options_without_innerhtml() -> None:
    """Model ids come from a founder-settable base_url — untrusted markup.

    Guards against a regression to `innerHTML = ...<option value="${m}">...`.
    """
    src = _SETTINGS_HTML.read_text(encoding="utf-8")
    assert "fillOptions" in src
    assert "<option value=\"${" not in src
    # No innerHTML assignment at all: the safe `= ''` clears are textContent
    # now, so any reappearance is a real interpolation to review.
    # (`hx-swap="innerHTML"` attributes are untouched — no `.innerHTML =`.)
    assert ".innerHTML =" not in src


def test_settings_page_escapes_a_hostile_model_id(workspace: Paths) -> None:
    """End-to-end: a model id with markup is never reflected as raw HTML."""
    from ai_organism.llm.settings import save_llm_settings
    save_llm_settings(workspace.db_path, provider="mock",
                      model='</option><script>alert(1)</script>',
                      base_url="", api_key=None, updated_by="test")
    body = _client(workspace).get("/settings").text
    assert "<script>alert(1)</script>" not in body

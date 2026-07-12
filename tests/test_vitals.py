"""Vital signs: compute_vitals over a hand-built DB, plus the dashboard panel."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ai_organism.bootstrap import seed_default_org, write_defaults
from ai_organism.config import load_role_templates
from ai_organism.db import connect, init_db
from ai_organism.org import OrgRegistry
from ai_organism.storage.paths import Paths
from ai_organism.util import now_iso
from ai_organism.vitals import compute_vitals, record_snapshot, vitals_series


@pytest.fixture()
def workspace(tmp_path: Path) -> Paths:
    p = Paths(root=tmp_path)
    p.ensure()
    write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
    init_db(p.db_path)
    return p


def _seed(ws: Paths) -> dict[str, str]:
    roles = load_role_templates(ws.roles_dir)
    return seed_default_org(ws, OrgRegistry(ws.db_path), roles)


def _add_turn(ws: Paths, agent_id: str, *, tokens: int, ts: str) -> None:
    with connect(ws.db_path) as c:
        c.execute(
            "INSERT INTO turns (ts, agent_id, prompt_tokens, output_tokens, "
            "duration_ms, backend, summary) VALUES (?, ?, ?, ?, ?, 'mock', 'x')",
            (ts, agent_id, tokens // 2, tokens - tokens // 2, 100),
        )


# ---------------------------------------------------------------------------

def test_empty_db_is_dormant(workspace: Paths) -> None:
    v = compute_vitals(workspace.db_path)
    assert v.state == "dormant"
    assert v.alive is False
    assert v.cells == 0
    assert v.pulse_bpm == 0
    assert "No active agents" in v.notes[0]


def test_seeded_but_never_run_is_awakening(workspace: Paths) -> None:
    _seed(workspace)
    v = compute_vitals(workspace.db_path)
    assert v.state == "awakening"
    assert v.cells == 8
    assert v.organs >= 1
    assert v.alive is False


def test_recent_turns_produce_pulse_and_metabolism(workspace: Paths) -> None:
    ids = _seed(workspace)
    ceo = next(iter(ids.values()))
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    # 5 turns inside a 10-minute window, 1000 tokens each.
    for i in range(5):
        ts = (now - timedelta(minutes=i)).isoformat(timespec="microseconds")
        _add_turn(workspace, ceo, tokens=1000, ts=ts)
    v = compute_vitals(workspace.db_path, now=now, window_minutes=10)
    assert v.alive is True
    assert v.pulse_bpm == pytest.approx(0.5)        # 5 turns / 10 min
    assert v.metabolism_tpm == pytest.approx(500.0)  # 5000 tokens / 10 min
    assert v.last_heartbeat is not None
    assert v.pulse_descriptor in ("resting", "active", "racing")


def test_old_turns_do_not_count_toward_pulse(workspace: Paths) -> None:
    ids = _seed(workspace)
    ceo = next(iter(ids.values()))
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    old = (now - timedelta(hours=2)).isoformat(timespec="microseconds")
    _add_turn(workspace, ceo, tokens=1000, ts=old)
    v = compute_vitals(workspace.db_path, now=now, window_minutes=10)
    assert v.pulse_bpm == 0
    assert v.alive is False
    # Has run before, but quiet now and not paused → resting.
    assert v.state == "resting"


def test_paused_lowers_responsiveness(workspace: Paths) -> None:
    _seed(workspace)
    v_live = compute_vitals(workspace.db_path, paused=False, shutdown=False)
    v_paused = compute_vitals(workspace.db_path, paused=True, shutdown=False)
    assert v_paused.components["responsiveness"] < v_live.components["responsiveness"]
    assert any("paused" in n.lower() for n in v_paused.notes)


def test_shutdown_is_feverish_and_stressed(workspace: Paths) -> None:
    _seed(workspace)
    v = compute_vitals(workspace.db_path, shutdown=True)
    assert v.state == "feverish"
    assert v.stress >= 40
    assert v.components["responsiveness"] == 0


def test_escalations_raise_stress_and_dampen_stability(workspace: Paths) -> None:
    ids = _seed(workspace)
    ceo = next(iter(ids.values()))
    with connect(workspace.db_path) as c:
        for _ in range(5):
            c.execute(
                "INSERT INTO messages (ts, sender_id, recipient_id, kind, body) "
                "VALUES (?, ?, NULL, 'escalation', 'help')",
                (now_iso(), ceo),
            )
    v = compute_vitals(workspace.db_path)
    assert v.escalations == 5
    assert v.stress >= 60
    assert v.state == "feverish"


def test_old_escalations_age_out_of_stress(workspace: Paths) -> None:
    """Escalations have no 'resolved' state, so they must be counted over a
    recent window — otherwise a long-lived org reads `feverish` forever once a
    few have ever been raised. Stale escalations should not depress vitality."""
    from ai_organism.vitals import ESCALATION_WINDOW_MINUTES

    ids = _seed(workspace)
    ceo = next(iter(ids.values()))
    now = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
    stale_ts = (
        now - timedelta(minutes=ESCALATION_WINDOW_MINUTES + 60)
    ).isoformat(timespec="microseconds")
    with connect(workspace.db_path) as c:
        for _ in range(5):
            c.execute(
                "INSERT INTO messages (ts, sender_id, recipient_id, kind, body) "
                "VALUES (?, ?, NULL, 'escalation', 'old help')",
                (stale_ts, ceo),
            )
    v = compute_vitals(workspace.db_path, now=now)
    # All five escalations are older than the window → no current pressure.
    assert v.escalations == 0
    assert v.state != "feverish"

    # A fresh escalation still registers immediately.
    with connect(workspace.db_path) as c:
        c.execute(
            "INSERT INTO messages (ts, sender_id, recipient_id, kind, body) "
            "VALUES (?, ?, NULL, 'escalation', 'new help')",
            (now.isoformat(timespec="microseconds"), ceo),
        )
    v2 = compute_vitals(workspace.db_path, now=now)
    assert v2.escalations == 1


def test_adaptation_reads_latest_composite_kpi(workspace: Paths) -> None:
    ids = _seed(workspace)
    agents = list(ids.values())[:2]
    with connect(workspace.db_path) as c:
        # Two periods; the latest (P0002) should win per agent.
        c.execute("INSERT INTO kpis (agent_id, period, metric, value) VALUES (?,?,?,?)",
                  (agents[0], "P0001", "composite", 0.2))
        c.execute("INSERT INTO kpis (agent_id, period, metric, value) VALUES (?,?,?,?)",
                  (agents[0], "P0002", "composite", 0.8))
        c.execute("INSERT INTO kpis (agent_id, period, metric, value) VALUES (?,?,?,?)",
                  (agents[1], "P0002", "composite", 0.6))
    v = compute_vitals(workspace.db_path)
    # mean(0.8, 0.6) == 0.7
    assert v.adaptation == pytest.approx(0.7)


def test_adaptation_is_none_without_kpis(workspace: Paths) -> None:
    _seed(workspace)
    assert compute_vitals(workspace.db_path).adaptation is None


def test_budget_consumption_affects_sustainability(workspace: Paths) -> None:
    ids = _seed(workspace)
    ceo = next(iter(ids.values()))
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    ts = now.isoformat(timespec="microseconds")
    _add_turn(workspace, ceo, tokens=9500, ts=ts)
    v = compute_vitals(workspace.db_path, token_budget=10_000, now=now)
    assert v.budget_pct == 95
    assert v.components["sustainability"] < 60
    assert v.tokens_today == 9500


def test_vitality_is_bounded_and_components_present(workspace: Paths) -> None:
    _seed(workspace)
    v = compute_vitals(workspace.db_path)
    assert 0 <= v.vitality <= 100
    assert set(v.components) == {
        "throughput", "stability", "responsiveness", "sustainability"
    }
    for score in v.components.values():
        assert 0 <= score <= 100


def test_to_dict_is_json_serializable(workspace: Paths) -> None:
    import json
    _seed(workspace)
    v = compute_vitals(workspace.db_path)
    d = v.to_dict()
    json.dumps(d)  # must not raise
    assert d["state_label"]
    assert "pulse_descriptor" in d


# ---- snapshot time series -------------------------------------------------

def test_snapshot_records_and_series_is_oldest_first(workspace: Paths) -> None:
    _seed(workspace)
    base = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    for i in range(4):
        v = record_snapshot(workspace.db_path, now=base + timedelta(minutes=i),
                            min_interval_s=0)
        assert v is not None
    series = vitals_series(workspace.db_path)
    assert len(series) == 4
    # oldest → newest
    assert series[0]["ts"] < series[-1]["ts"]
    assert all("vitality" in s and "pulse_bpm" in s for s in series)


def test_snapshot_throttles_within_interval(workspace: Paths) -> None:
    _seed(workspace)
    base = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    assert record_snapshot(workspace.db_path, now=base, min_interval_s=30) is not None
    # 10s later, inside the 30s window → throttled (no write).
    assert record_snapshot(workspace.db_path, now=base + timedelta(seconds=10),
                          min_interval_s=30) is None
    # 40s later → writes again.
    assert record_snapshot(workspace.db_path, now=base + timedelta(seconds=40),
                          min_interval_s=30) is not None
    assert len(vitals_series(workspace.db_path)) == 2


def test_empty_series_when_never_snapshotted(workspace: Paths) -> None:
    _seed(workspace)
    assert vitals_series(workspace.db_path) == []


# ---- dashboard surface ----------------------------------------------------

def test_dashboard_vitals_partial_and_api(workspace: Paths) -> None:
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from ai_organism.web.app import build_app
    _seed(workspace)
    client = TestClient(build_app(workspace), raise_server_exceptions=True)

    partial = client.get("/vitals.partial")
    assert partial.status_code == 200
    assert "vitals-card" in partial.text
    assert "vitality" in partial.text

    api = client.get("/api/v1/vitals")
    assert api.status_code == 200
    data = api.json()
    assert data["state"] == "awakening"
    assert "vitality" in data and "pulse_bpm" in data

    # The Overview embeds the live poller.
    assert "/vitals.partial" in client.get("/").text


def test_vitals_partial_shows_sparkline_with_history(workspace: Paths) -> None:
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from ai_organism.web.app import build_app
    _seed(workspace)
    base = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    for i in range(5):
        record_snapshot(workspace.db_path, now=base + timedelta(minutes=i),
                       min_interval_s=0)
    client = TestClient(build_app(workspace), raise_server_exceptions=True)
    text = client.get("/vitals.partial").text
    assert "polyline points" in text  # the sparkline trace
    assert "vitals-spark" in text


def test_metrics_expose_vital_gauges(workspace: Paths) -> None:
    pytest.importorskip("fastapi.testclient")
    from fastapi.testclient import TestClient

    from ai_organism.web.app import build_app
    _seed(workspace)
    client = TestClient(build_app(workspace), raise_server_exceptions=True)
    body = client.get("/metrics").text
    for gauge in ("ai_organism_vitality", "ai_organism_pulse_bpm",
                  "ai_organism_metabolism_tpm", "ai_organism_stress",
                  "ai_organism_generation"):
        assert gauge in body


# ---------------------------------------------------------------------------
# Ground truth: the verification vital (% of done work machine-checked)
# ---------------------------------------------------------------------------

def test_verification_vital_reads_machine_checked_share(workspace: Paths) -> None:
    _seed(workspace)
    ts = now_iso()
    with connect(workspace.db_path) as c:
        c.execute(
            "INSERT INTO tasks (id, title, status, created_ts, updated_ts) "
            "VALUES ('t-claimed', 'claimed win', 'done', ?, ?)", (ts, ts))
        c.execute(
            "INSERT INTO tasks (id, title, status, created_ts, updated_ts, "
            "evaluator_id, eval_score) "
            "VALUES ('t-verified', 'verified win', 'done', ?, ?, "
            "'verifier:auto', 1.0)", (ts, ts))
    v = compute_vitals(workspace.db_path)
    assert v.verified_done == 1
    assert v.verification == 50
    assert v.to_dict()["verification"] == 50


def test_verification_vital_none_without_done_tasks(workspace: Paths) -> None:
    _seed(workspace)
    v = compute_vitals(workspace.db_path)
    assert v.verified_done == 0
    assert v.verification is None
    assert v.to_dict()["verification"] is None

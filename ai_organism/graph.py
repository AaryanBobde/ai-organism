"""Organism graph — the data behind the living-canvas view.

A single pure read that returns the organism as a graph the browser can animate:

* **nodes**  — the Founder plus every active agent (cell), each tagged with the
  signals that drive its on-screen appearance: role, rank, genome *generation*,
  *fitness* (latest composite KPI → a health class), and whether it has *pulsed*
  recently (took a turn inside the pulse window).
* **edges**  — the reporting hierarchy (who reports to whom); agents with no
  manager report to the Founder.
* **flows**  — the most recent messages as directed sender→recipient events, so
  the canvas can send particles travelling along the lines in real time.

No mutation, cheap to poll. See ``web.app`` ``/api/v1/organism`` and the
``/organism`` page.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .db import connect

FOUNDER_ID = "__founder__"

DEFAULT_PULSE_WINDOW_S = 120
DEFAULT_FLOW_LIMIT = 40


def _health(fit: float | None) -> str:
    if fit is None:
        return "unknown"
    if fit >= 0.66:
        return "good"
    if fit >= 0.4:
        return "fair"
    return "poor"


def organism_graph(
    db_path: Path | str,
    *,
    flow_limit: int = DEFAULT_FLOW_LIMIT,
    pulse_window_s: int = DEFAULT_PULSE_WINDOW_S,
    now: datetime | None = None,
) -> dict[str, Any]:
    db_path = Path(db_path)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    flow_limit = max(0, min(200, int(flow_limit)))
    pulse_cutoff = (now - timedelta(seconds=max(1, int(pulse_window_s)))).isoformat(
        timespec="microseconds"
    )

    with connect(db_path) as c:
        agents = c.execute(
            "SELECT id, name, role, rank, manager_id FROM agents "
            "WHERE status='active' ORDER BY rank, hire_date"
        ).fetchall()
        gen_by_agent = {
            r["agent_id"]: int(r["generation"])
            for r in c.execute(
                "SELECT ga.agent_id, g.generation FROM genome_assignments ga "
                "JOIN genomes g ON g.id = ga.genome_id"
            ).fetchall()
        }
        fit_by_agent = {
            r["agent_id"]: float(r["value"])
            for r in c.execute(
                "SELECT k.agent_id, k.value FROM kpis k WHERE k.metric='composite' "
                "AND k.period = (SELECT MAX(k2.period) FROM kpis k2 "
                "WHERE k2.agent_id=k.agent_id AND k2.metric='composite')"
            ).fetchall()
        }
        pulsed = {
            r["agent_id"]
            for r in c.execute(
                "SELECT DISTINCT agent_id FROM turns WHERE ts >= ?", (pulse_cutoff,)
            ).fetchall()
        }
        flows_rows = (
            c.execute(
                "SELECT id, sender_id, recipient_id, kind FROM messages "
                "ORDER BY id DESC LIMIT ?",
                (flow_limit,),
            ).fetchall()
            if flow_limit
            else []
        )

    active_ids = {a["id"] for a in agents}

    nodes: list[dict[str, Any]] = [{
        "id": FOUNDER_ID, "name": "Founder", "role": "founder",
        "rank": 0, "kind": "founder", "generation": None,
        "fitness": None, "health": "founder", "pulse": False,
    }]
    edges: list[dict[str, str]] = []
    for a in agents:
        fit = fit_by_agent.get(a["id"])
        nodes.append({
            "id": a["id"], "name": a["name"], "role": a["role"],
            "rank": int(a["rank"]), "kind": "agent",
            "generation": gen_by_agent.get(a["id"]),
            "fitness": fit, "health": _health(fit),
            "pulse": a["id"] in pulsed,
        })
        mgr = a["manager_id"] if a["manager_id"] in active_ids else FOUNDER_ID
        edges.append({"source": mgr, "target": a["id"], "kind": "reports"})

    def _endpoint(mid: str | None) -> str | None:
        # NULL sender/recipient means the Founder (directives in, escalations out).
        if mid is None:
            return FOUNDER_ID
        return mid if mid in active_ids else None

    flows: list[dict[str, Any]] = []
    for r in flows_rows:
        src = _endpoint(r["sender_id"])
        dst = _endpoint(r["recipient_id"])
        if src is None or dst is None or src == dst:
            continue
        flows.append({
            "id": int(r["id"]), "source": src, "target": dst,
            "kind": r["kind"] or "message",
        })
    flows.reverse()  # oldest → newest, so the canvas animates them in order

    return {"nodes": nodes, "edges": edges, "flows": flows,
            "founder_id": FOUNDER_ID}

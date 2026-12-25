"""FastAPI app for the Founder dashboard.

Build via `build_app(paths)` for tests, or import `app` (auto-built from the
AI_ORGANISM_ROOT env var or the current working directory) for `uvicorn ai_organism.web.app:app`.
"""
from __future__ import annotations

import json
import os
import re
import secrets
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from ..control import ControlState
from ..db import connect
from ..memory import EpisodicMemory
from ..org import OrgRegistry
from ..storage.paths import Paths
from ..util import read_audit_payload


_TEMPLATE_DIR = Path(__file__).parent / "templates"


def install_same_origin_guard(app: FastAPI, *, exempt_prefixes: tuple[str, ...] = ()) -> None:
    """Reject state-changing requests whose Origin doesn't match the Host.

    The dashboard usually runs with no auth on localhost and every control is
    a plain form POST — so without this, any web page the Founder visits could
    fire requests at it (worst case: point /control/llm at an attacker's
    base_url and the gateway hot-reload sends the saved API key there on the
    next turn). Browsers attach an Origin header to cross-site POSTs; a
    mismatch — or the opaque "null" origin — is refused. Non-browser clients
    (curl, the CLI, tests, federation peers) send no Origin and pass.
    """
    from urllib.parse import urlsplit

    @app.middleware("http")
    async def _same_origin_mw(request: Request, call_next):
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            p = request.url.path
            if not any(p.startswith(pre) for pre in exempt_prefixes):
                origin = request.headers.get("origin", "").strip()
                if origin:
                    host = request.headers.get("host", "").strip()
                    if origin.lower() == "null" or urlsplit(origin).netloc != host:
                        return JSONResponse(
                            {"detail": "cross-origin request rejected"},
                            status_code=403,
                        )
        return await call_next(request)


def build_app(paths: Paths) -> FastAPI:
    if not paths.db_path.exists():
        raise RuntimeError(f"AI Organism DB not found at {paths.db_path}")
    # A company created by an older version gains new tables/columns here.
    from ..db import ensure_migrated
    ensure_migrated(paths.db_path)
    from ..logging_config import configure_logging
    configure_logging()  # uvicorn path bypasses the CLI callback
    templates = Jinja2Templates(directory=str(_TEMPLATE_DIR))
    templates.env.filters["short"] = lambda s, n=80: (s or "")[:n]
    from .. import __version__
    app = FastAPI(title="AI Organism Founder Dashboard", version=__version__)
    # Federation peers POST server-to-server (no Origin header, own auth) —
    # exempt so a proxy that forwards Origin can't lock them out.
    install_same_origin_guard(app, exempt_prefixes=("/api/v1/federation/",))
    ctrl = ControlState(paths.db_path)
    reg = OrgRegistry(paths.db_path)

    # ---- dashboard auth (OFF by default) ----
    # The dashboard is a local single-user Founder console; the only secret it
    # asks for is the LLM API key (Settings page). Bearer-token gating on
    # /control/* and /api/v1/* is OPT-IN and only useful when exposing the
    # dashboard beyond localhost via a proxy that injects the header.
    #
    #   dashboard_auth = "off"  → never enforce (also ignores any token/env)
    #   dashboard_auth = "auto" → enforce iff a token is configured  (default)
    #   dashboard_auth = "on"   → enforce iff a token is configured
    #
    # The token comes from the AI_ORGANISM_DASHBOARD_TOKEN env var (preferred
    # for container deployments — docker-compose.yml passes it through) or the
    # data/.dashboard_token file. `ai-organism init` no longer creates a token,
    # so the default is no auth.
    # Federation endpoints (/api/v1/federation/*) authenticate peers separately.
    from ..config import CompanyConfig as _CC
    try:
        _auth_mode = (_CC.load(paths.company_yaml).dashboard_auth or "auto").lower()
    except Exception:
        _auth_mode = "auto"
    _token: str | None = None
    if _auth_mode != "off":
        _token = os.environ.get("AI_ORGANISM_DASHBOARD_TOKEN", "").strip() or None
        if _token is None:
            _token_path = paths.data_dir / ".dashboard_token"
            if _token_path.exists():
                try:
                    _token = _token_path.read_text(encoding="utf-8").strip() or None
                except OSError:
                    _token = None

    @app.middleware("http")
    async def _auth_mw(request: Request, call_next):
        if _token is not None:
            p = request.url.path
            # When a token is configured, gate *everything* — including HTML
            # pages and the `*.partial` polling endpoints, which otherwise served
            # the full org state with no token. The only exception is the
            # federation API, whose peers authenticate separately (peer
            # bearer/HMAC), so it must not demand the Founder dashboard token.
            # In a real deployment the reverse proxy that exposes the dashboard
            # injects this header on every request. /healthz stays open so
            # container/load-balancer health checks (which can't send the
            # header) keep working — it discloses nothing but liveness.
            if p != "/healthz" and not p.startswith("/api/v1/federation/"):
                from fastapi.responses import JSONResponse
                hdr = request.headers.get("authorization", "")
                parts = hdr.split(None, 1)
                # A bare "Authorization: bearer" (no token) must 401, not 500.
                if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
                    return JSONResponse({"detail": "auth required"}, status_code=401)
                if not secrets.compare_digest(parts[1].strip(), _token):
                    return JSONResponse({"detail": "bad token"}, status_code=403)
        return await call_next(request)

    # ---- helpers ----

    def _agent_index() -> dict[str, dict]:
        """Map agent_id -> {name, role, status} so the UI can show names, not UUIDs."""
        with connect(paths.db_path) as c:
            rows = c.execute("SELECT id, name, role, status FROM agents").fetchall()
        return {
            r["id"]: {"name": r["name"], "role": r["role"], "status": r["status"]}
            for r in rows
        }

    def _open_escalations() -> int:
        """Escalations to the Founder that have no Founder reply yet.

        Approval-request notices are excluded: the Approvals queue (and its
        own badge) is where those get decided, and a chat reply here would
        not approve anything. Counting them too showed dozens of "open
        escalations" that were already settled on the Approvals page.
        """
        with connect(paths.db_path) as c:
            return c.execute(
                "SELECT COUNT(*) AS n FROM messages m "
                "WHERE m.kind='escalation' AND m.recipient_id IS NULL "
                "AND m.subject NOT LIKE 'approval requested:%' "
                "AND NOT EXISTS (SELECT 1 FROM messages r "
                "  WHERE r.sender_id IS NULL AND r.in_reply_to = m.id)"
            ).fetchone()["n"]

    def _open_approvals() -> int:
        """Tool-call approvals still awaiting a Founder decision."""
        with connect(paths.db_path) as c:
            return c.execute(
                "SELECT COUNT(*) AS n FROM tool_approvals WHERE status='pending'"
            ).fetchone()["n"]

    def _ctx(request: Request, **extra) -> dict:
        names = _agent_index()
        # Active agents for the global directive composer + command palette,
        # derived from the index we already fetched (no extra query).
        nav_agents = sorted(
            ({"id": aid, "name": v["name"], "role": v["role"]}
             for aid, v in names.items() if v["status"] == "active"),
            key=lambda a: a["name"].lower(),
        )
        return {
            "request": request,
            "paused": ctrl.is_paused(),
            "shutdown": ctrl.is_shutdown_requested(),
            "worker_running": _worker_status()["running"],
            "names": names,
            "nav_agents": nav_agents,
            "n_esc_open": _open_escalations(),
            "n_appr_open": _open_approvals(),
            "onboarding_pending": _onboarding_pending(),
            **extra,
        }

    def _company_name() -> str:
        from ..config import CompanyConfig
        return CompanyConfig.load(paths.company_yaml).name

    def _ensure_org_seeded() -> None:
        """Hire the default org if nobody is active.

        `ai-organism init` creates the company but not the staff; a founder
        driving everything from the browser would otherwise hit "no active
        agents" on their very first directive.
        """
        if reg.all_active():
            return
        from ..bootstrap import seed_default_org
        from ..config import load_role_templates
        seed_default_org(paths, reg, load_role_templates(paths.roles_dir))

    # ---- onboarding state (the /welcome guided setup) ----
    # One ControlState key: "" (never seen) → "started" (opened, not finished)
    # → "done" (finished or explicitly skipped).
    _OB_KEY = "onboarding"

    def _onboarding_pending() -> bool:
        """Show setup affordances until the guide is finished — but stop
        nagging once a provider has been saved (the guide's core job)."""
        if (ctrl.get(_OB_KEY) or "") == "done":
            return False
        from ..llm.settings import load_llm_settings
        return load_llm_settings(paths.db_path) is None

    # Maps the organism's state to an accent color + glyph the templates render.
    # Colors come from the Field Station palette (see base.html tokens).
    _VITALS_THEME = {
        "thriving":  {"color": "#8fd07c", "glyph": "❧", "tag": "ok"},
        "steady":    {"color": "#a9c99b", "glyph": "◷", "tag": "ok"},
        "strained":  {"color": "#e5b95e", "glyph": "◑", "tag": "warn"},
        "feverish":  {"color": "#e5847a", "glyph": "✺", "tag": "danger"},
        "resting":   {"color": "#bda7e0", "glyph": "☾", "tag": "idle"},
        "awakening": {"color": "#cfd489", "glyph": "✶", "tag": "idle"},
        "dormant":   {"color": "#6d7c68", "glyph": "○", "tag": "idle"},
    }

    def _vitals_spark(limit: int = 60) -> dict | None:
        """Build SVG sparkline geometry for the vitality trace (or None if <2 pts)."""
        from ..vitals import vitals_series
        series = vitals_series(paths.db_path, limit=limit)
        if len(series) < 2:
            return None
        w, h, pad = 240.0, 44.0, 4.0
        n = len(series)
        xs = [pad + (w - 2 * pad) * i / (n - 1) for i in range(n)]
        ys = [h - pad - (h - 2 * pad) * (s["vitality"] / 100) for s in series]
        line = " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, ys))
        area = (f"M{xs[0]:.1f},{h:.1f} "
                + " ".join(f"L{x:.1f},{y:.1f}" for x, y in zip(xs, ys))
                + f" L{xs[-1]:.1f},{h:.1f} Z")
        return {"w": w, "h": h, "line": line, "area": area,
                "last_x": round(xs[-1], 1), "last_y": round(ys[-1], 1),
                "points": n}

    def _vitals_view() -> dict:
        """Compute Vitals + the geometry/colors the vitals panel renders with."""
        import math
        from ..config import CompanyConfig
        from ..vitals import compute_vitals
        cfg = CompanyConfig.load(paths.company_yaml)
        v = compute_vitals(
            paths.db_path,
            token_budget=int(cfg.tokens_per_day_global or 0),
            paused=ctrl.is_paused(),
            shutdown=ctrl.is_shutdown_requested(),
        )
        theme = _VITALS_THEME.get(v.state, _VITALS_THEME["dormant"])
        circumference = 2 * math.pi * 52  # ring radius 52
        dash = circumference * (1 - v.vitality / 100)
        return {
            "v": v.to_dict(),
            "vitals_color": theme["color"],
            "vitals_glyph": theme["glyph"],
            "vitals_tag": theme["tag"],
            "ring_circ": round(circumference, 1),
            "ring_dash": round(dash, 1),
            "vitals_spark": _vitals_spark(),
        }

    def _friendly_turn_error(err: str, model: str) -> str:
        """Translate a raw failed-turn error into something a founder can act on."""
        if "429" in err:
            if "generativelanguage.googleapis.com" in err:
                return (f"Google Gemini is rejecting every request (429 — quota "
                        f"exceeded). The free-tier allowance for “{model}” is "
                        f"used up for now. Switch to a model with more free "
                        f"quota in Settings, or wait for the daily reset.")
            return ("The AI provider is rate-limiting requests (HTTP 429). "
                    "Agents will keep retrying; consider a different model or "
                    "a higher-quota plan in Settings.")
        if "401" in err or "403" in err:
            return ("The AI provider rejected the API key (auth error). "
                    "Re-check the key in Settings → test connection.")
        if "404" in err:
            return (f"The model “{model}” was not found at the provider — it "
                    f"may be retired. Pick a current model in Settings.")
        first = err.splitlines()[0] if err else "unknown error"
        return f"Agent turns keep failing: {first}"

    def _turn_health() -> dict | None:
        """Detect the worst dashboard lie: a worker that looks busy while every
        turn silently fails (dead model, exhausted quota, revoked key). Returns
        None when healthy, else a dict the overview renders as a banner."""
        with connect(paths.db_path) as c:
            rows = c.execute(
                "SELECT status, error FROM turn_runs "
                "ORDER BY id DESC LIMIT 20").fetchall()
        fails = []
        for r in rows:
            if r["status"] == "running":
                continue  # in-flight, undecided — don't break the streak
            if r["status"] not in ("failed", "crashed"):
                break  # a completed turn ends the bad streak
            fails.append(r)
        if len(fails) < 2:  # a lone hiccup self-heals; don't cry wolf
            return None
        return {"n": len(fails), "raw": (fails[0]["error"] or "").strip()[:300]}

    def _overview_dynamic() -> dict:
        """The live bits of the Overview, shared by the page and its poller."""
        from datetime import datetime, timezone
        from ..config import CompanyConfig
        from ..llm.settings import resolve_backend
        cfg = CompanyConfig.load(paths.company_yaml)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with connect(paths.db_path) as c:
            tokens_today = c.execute(
                "SELECT COALESCE(SUM(prompt_tokens+output_tokens), 0) AS n "
                "FROM turns WHERE substr(ts,1,10)=?", (today,),
            ).fetchone()["n"]
        resolved = resolve_backend(paths.db_path, default_backend=cfg.default_backend)
        budget = int(cfg.tokens_per_day_global or 0)
        budget_pct = int(min(100, round(100 * tokens_today / budget))) if budget else 0
        health = _turn_health()
        if health:
            health["msg"] = _friendly_turn_error(health["raw"], resolved.model)
        return {
            "provider_label": resolved.provider.label,
            "provider_model": resolved.model,
            "provider_has_key": (bool(resolved.api_key) or not resolved.provider.requires_key),
            "tokens_today": tokens_today, "budget": budget, "budget_pct": budget_pct,
            "worker": _worker_status(),
            "turn_health": health,
        }

    # ---- routes ----

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request):
        # A brand-new company (never opened, nothing configured, no history)
        # lands in the guided setup once; after that the guide is reachable
        # from the rail and the setup callout until finished or skipped.
        if not (ctrl.get(_OB_KEY) or ""):
            from ..config import CompanyConfig
            from ..llm.settings import resolve_backend
            with connect(paths.db_path) as c:
                fresh = c.execute(
                    "SELECT COUNT(*) AS n FROM turns").fetchone()["n"] == 0
            if fresh:
                cfg = CompanyConfig.load(paths.company_yaml)
                resolved = resolve_backend(
                    paths.db_path, default_backend=cfg.default_backend)
                if not resolved.provider.id:
                    return RedirectResponse("/welcome", status_code=303)
        with connect(paths.db_path) as c:
            n_active = c.execute(
                "SELECT COUNT(*) AS n FROM agents WHERE status='active'"
            ).fetchone()["n"]
            n_fired = c.execute(
                "SELECT COUNT(*) AS n FROM agents WHERE status='fired'"
            ).fetchone()["n"]
            n_turns = c.execute("SELECT COUNT(*) AS n FROM turns").fetchone()["n"]
            tokens = c.execute(
                "SELECT COALESCE(SUM(prompt_tokens+output_tokens), 0) AS n FROM turns"
            ).fetchone()["n"]
            n_open_tasks = c.execute(
                "SELECT COUNT(*) AS n FROM tasks WHERE status IN ('open','in_progress')"
            ).fetchone()["n"]
        # Match the rail badge: count only escalations still awaiting a reply,
        # not every escalation ever raised (answered ones aren't "open").
        n_escalations = _open_escalations()
        active_agents = [
            {"id": a.id, "name": a.name, "role": a.role}
            for a in reg.all_active()
        ]
        return templates.TemplateResponse(request, "index.html", _ctx(
                request,
                company=_company_name(),
                n_active=n_active, n_fired=n_fired, n_turns=n_turns,
                tokens=tokens, n_open_tasks=n_open_tasks,
                n_escalations=n_escalations,
                active_agents=active_agents,
                **_overview_dynamic(),
            ),
        )

    @app.get("/overview/status.partial", response_class=HTMLResponse)
    def overview_status_partial(request: Request):
        return templates.TemplateResponse(
            request, "_overview_status.html", _ctx(request, **_overview_dynamic()),
        )

    @app.get("/vitals.partial", response_class=HTMLResponse)
    def vitals_partial(request: Request):
        return templates.TemplateResponse(
            request, "_vitals.html", _ctx(request, **_vitals_view()),
        )

    @app.get("/api/v1/vitals")
    def vitals_api():
        """Machine-readable vital signs — for monitoring or external dashboards."""
        from ..config import CompanyConfig
        from ..vitals import compute_vitals
        cfg = CompanyConfig.load(paths.company_yaml)
        v = compute_vitals(
            paths.db_path,
            token_budget=int(cfg.tokens_per_day_global or 0),
            paused=ctrl.is_paused(),
            shutdown=ctrl.is_shutdown_requested(),
        )
        return JSONResponse(v.to_dict())

    @app.get("/lifecycle.partial", response_class=HTMLResponse)
    def lifecycle_partial(request: Request, n: int = 14):
        from ..lifecycle import recent_events
        events = recent_events(paths.db_path, limit=max(1, min(50, n)))
        return templates.TemplateResponse(
            request, "_lifecycle.html", _ctx(request, events=events),
        )

    @app.get("/api/v1/organism")
    def organism_graph_api():
        """Graph (cells, reporting edges, recent message flows) for the canvas."""
        from ..graph import organism_graph
        return JSONResponse(organism_graph(paths.db_path))

    _EVO_TREND = {
        "improving":    {"color": "#8fd07c", "glyph": "▲", "label": "Improving"},
        "flat":         {"color": "#e5b95e", "glyph": "▶", "label": "Holding steady"},
        "declining":    {"color": "#e5847a", "glyph": "▼", "label": "Declining"},
        "insufficient": {"color": "#9aa896", "glyph": "·", "label": "Too early to tell"},
    }

    def _evolution_chart(cur: dict) -> dict | None:
        """SVG geometry for the fitness-by-generation learning curve."""
        rated = [p for p in cur["points"] if p["mean_fitness"] is not None]
        if len(rated) < 1:
            return None
        w, h = 640.0, 240.0
        pl, pr, pt, pb = 40.0, 16.0, 16.0, 28.0
        gens = [p["generation"] for p in rated]
        gmin, gmax = min(gens), max(gens)
        span = (gmax - gmin) or 1
        def px(g): return pl + (w - pl - pr) * ((g - gmin) / span)
        def py(f): return pt + (h - pt - pb) * (1 - max(0.0, min(1.0, f)))
        pts = [(px(p["generation"]), py(p["mean_fitness"])) for p in rated]
        line = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
        area = (f"M{pts[0][0]:.1f},{h - pb:.1f} "
                + " ".join(f"L{x:.1f},{y:.1f}" for x, y in pts)
                + f" L{pts[-1][0]:.1f},{h - pb:.1f} Z")
        dots = [{"x": round(x, 1), "y": round(y, 1),
                 "g": p["generation"], "f": p["mean_fitness"]}
                for (x, y), p in zip(pts, rated)]
        yticks = [{"v": v, "y": round(py(v), 1)} for v in (0.0, 0.25, 0.5, 0.75, 1.0)]
        return {"w": w, "h": h, "pb": h - pb, "line": line, "area": area,
                "dots": dots, "yticks": yticks}

    def _evolution_view() -> dict:
        from ..evolution_curve import evolution_curve
        cur = evolution_curve(paths.db_path)
        theme = _EVO_TREND.get(cur["trend"], _EVO_TREND["insufficient"])
        return {"cur": cur, "chart": _evolution_chart(cur),
                "evo_color": theme["color"], "evo_glyph": theme["glyph"],
                "evo_label": theme["label"]}

    @app.get("/api/v1/evolution")
    def evolution_api():
        """The learning curve as JSON: fitness-by-generation + trend verdict."""
        from ..evolution_curve import evolution_curve
        return JSONResponse(evolution_curve(paths.db_path))

    # ---- ecosystem (population dynamics · niches · diversity) ----

    _NICHE_THEME = {
        "grow":     {"color": "#8fd07c", "glyph": "▲", "label": "grow"},
        "steady":   {"color": "#93b8c9", "glyph": "●", "label": "steady"},
        "collapse": {"color": "#e5847a", "glyph": "▼", "label": "collapse"},
    }

    def _ecosystem_data() -> dict:
        """One read of all three evolutionary controllers, for the page + API."""
        from ..config import CompanyConfig
        from ..organism.config import organism_config_from_company
        from ..organism.diversity import (adaptive_mutation, fitness_stagnating,
                                          genome_diversity)
        from ..organism.niche import NicheDynamics, NichePolicy
        from ..organism.population import PopulationDynamics, PopulationPolicy

        cfg = CompanyConfig.load(paths.company_yaml)
        budget = int(cfg.tokens_per_day_global or 0)
        pc = getattr(cfg, "population", None)

        pop_policy = PopulationPolicy(
            enabled=True,
            min_population=getattr(pc, "min_population", 3),
            min_per_organ=getattr(pc, "min_per_organ", 1),
            max_cull_fraction=getattr(pc, "max_cull_fraction", 0.34),
            min_cull_fraction=getattr(pc, "min_cull_fraction", 0.0),
            per_capita_daily_tokens=getattr(pc, "per_capita_daily_tokens", 0),
            allow_backfilled_niche_fire=getattr(pc, "allow_backfilled_niche_fire", True),
        )
        pop = PopulationDynamics(paths.db_path, pop_policy, daily_budget=budget)
        st = pop.snapshot()

        npol = NichePolicy(
            enabled=True,
            backlog_per_agent_grow=getattr(cfg, "niche_backlog_per_agent_grow", 3.0),
            min_backlog_grow=getattr(cfg, "niche_min_backlog_grow", 3),
            idle_window_minutes=getattr(cfg, "niche_idle_window_minutes", 1440),
            collapse_min_agents=getattr(cfg, "niche_collapse_min_agents", 1),
        )
        niche = NicheDynamics(paths=paths, registry=OrgRegistry(paths.db_path),
                              policy=npol, population=pop)
        readings = [r.to_dict() for r in niche.assess()]

        oc = organism_config_from_company(cfg)
        with connect(paths.db_path) as c:
            div_roles = [r["role"] for r in c.execute(
                "SELECT DISTINCT role FROM genomes ORDER BY role"
            ).fetchall()]
        diversity = []
        for role in div_roles:
            dr = genome_diversity(paths.db_path, role)
            stagn = fitness_stagnating(paths.db_path, role)
            prob, strength = adaptive_mutation(
                dr.diversity, base=oc.mutation_prob,
                lo=oc.mutation_prob_min, hi=oc.mutation_prob_max,
                target=oc.diversity_target, gain=oc.diversity_gain,
                stagnating=stagn, stagnation_boost=oc.stagnation_boost)
            diversity.append({
                "role": role, "genomes": dr.genomes,
                "diversity": round(dr.diversity, 3),
                "stagnating": stagn,
                "mutation_prob": round(prob, 3),
                "mutation_strength": round(strength, 3),
            })

        return {
            "population": st.to_dict(),
            "niches": readings,
            "diversity": diversity,
            "enforced": {
                "population": bool(getattr(pc, "enabled", False)),
                "speciation": bool(getattr(cfg, "speciation_enabled", False)),
                "adaptive_mutation": bool(getattr(oc, "adaptive_mutation", False)),
            },
        }

    def _ecosystem_view() -> dict:
        d = _ecosystem_data()
        st = d["population"]
        cap = st["capacity"]
        pop_pct = None if not cap else int(round(100 * st["size"] / cap))
        # Floor marker position along the same axis as the population fill.
        floor_pct = (int(round(100 * st["floor"] / cap)) if cap else None)
        crowd_pct = int(round(100 * min(1.0, st["pressure"])))
        for n in d["niches"]:
            n["theme"] = _NICHE_THEME.get(n["verdict"], _NICHE_THEME["steady"])
        grow_n = sum(1 for n in d["niches"] if n["verdict"] == "grow")
        collapse_n = sum(1 for n in d["niches"] if n["verdict"] == "collapse")
        mean_div = (round(sum(x["diversity"] for x in d["diversity"]) / len(d["diversity"]), 2)
                    if d["diversity"] else None)
        return {**d, "pop_pct": pop_pct, "floor_pct": floor_pct,
                "crowd_pct": crowd_pct, "grow_n": grow_n,
                "collapse_n": collapse_n, "mean_div": mean_div}

    @app.get("/api/v1/ecosystem")
    def ecosystem_api():
        """Population dynamics + niches + diversity, as one JSON document."""
        return JSONResponse(_ecosystem_data())

    @app.get("/ecosystem", response_class=HTMLResponse)
    def ecosystem_view(request: Request):
        return templates.TemplateResponse(
            request, "ecosystem.html", _ctx(request, **_ecosystem_view()),
        )

    def _phylogeny_layout() -> dict:
        """Lay the genome forest out as a layered tree (generation = row)."""
        from ..phylogeny import phylogeny
        ph = phylogeny(paths.db_path)
        gens = ph["generations"]
        nodes = ph["nodes"]
        if not nodes:
            return {"ph": ph, "svg": None}
        row_h = 120.0
        top, pad_x = 48.0, 60.0
        width = 900.0
        gen_index = {g: i for i, g in enumerate(gens)}
        height = top * 2 + max(1, len(gens) - 1) * row_h
        pos: dict[int, dict] = {}
        for g in gens:
            row = [n for n in nodes if n["generation"] == g]
            n = len(row)
            y = top + gen_index[g] * row_h
            # Cinematic stagger: reveal generation by generation, top to bottom.
            row_delay = gen_index[g] * 0.45
            for i, node in enumerate(row):
                x = (width / (n + 1)) * (i + 1) if n > 1 else width / 2
                pos[node["id"]] = {**node, "x": round(x, 1), "y": round(y, 1),
                                   "gi": gen_index[g],
                                   "delay": round(row_delay + i * 0.08, 2)}
        # Curved parent→child edges (top→down); the child's row delay drives the
        # draw-in so an edge appears just as its child does.
        edge_paths = []
        for e in ph["edges"]:
            a, b = pos.get(e["parent"]), pos.get(e["child"])
            if not a or not b:
                continue
            my = (a["y"] + b["y"]) / 2
            edge_paths.append({
                "d": f"M{a['x']},{a['y']} C{a['x']},{my} {b['x']},{my} {b['x']},{b['y']}",
                "kind": e["kind"],
                "delay": b.get("delay", 0.0),
            })
        return {
            "ph": ph,
            "svg": {
                "w": width, "h": round(height, 1),
                "nodes": list(pos.values()),
                "edges": edge_paths,
                "rows": [{"g": g, "y": round(top + gen_index[g] * row_h, 1)} for g in gens],
            },
        }

    @app.get("/api/v1/phylogeny")
    def phylogeny_api():
        """The genome family tree as JSON: nodes + parent→child lineage edges."""
        from ..phylogeny import phylogeny
        return JSONResponse(phylogeny(paths.db_path))

    @app.get("/lineage", response_class=HTMLResponse)
    def lineage_view(request: Request):
        return templates.TemplateResponse(
            request, "lineage.html", _ctx(request, **_phylogeny_layout()),
        )

    @app.get("/evolution", response_class=HTMLResponse)
    def evolution_view(request: Request):
        return templates.TemplateResponse(
            request, "evolution.html", _ctx(request, **_evolution_view()),
        )

    @app.get("/organism", response_class=HTMLResponse)
    def organism_view(request: Request):
        return templates.TemplateResponse(request, "organism.html", _ctx(request))

    @app.get("/turns.partial", response_class=HTMLResponse)
    def turns_partial(request: Request, n: int = 20):
        with connect(paths.db_path) as c:
            rows = c.execute(
                "SELECT id, ts, agent_id, prompt_tokens, output_tokens, "
                "duration_ms, backend, summary FROM turns "
                "ORDER BY id DESC LIMIT ?",
                (max(1, min(200, n)),),
            ).fetchall()
        return templates.TemplateResponse(request, "_turns_table.html", _ctx(request, turns=[dict(r) for r in rows]),
        )

    @app.get("/org", response_class=HTMLResponse)
    def org(request: Request):
        agents = reg.all_active()
        by_mgr: dict[str | None, list] = {}
        for a in agents:
            by_mgr.setdefault(a.manager_id, []).append(a)

        # Living-roster signals: each agent's genome generation (evolution) and
        # most-recent finalized composite KPI (fitness → a health dot).
        with connect(paths.db_path) as c:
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

        def _health(fit: float | None) -> str:
            if fit is None:
                return "unknown"
            if fit >= 0.66:
                return "good"
            if fit >= 0.4:
                return "fair"
            return "poor"

        def render(parent_id: str | None, depth: int) -> list[dict]:
            out: list[dict] = []
            for a in by_mgr.get(parent_id, []):
                fit = fit_by_agent.get(a.id)
                out.append({
                    "id": a.id, "name": a.name, "role": a.role,
                    "rank": a.rank, "depth": depth,
                    "generation": gen_by_agent.get(a.id),
                    "fitness": fit,
                    "health": _health(fit),
                })
                out.extend(render(a.id, depth + 1))
            return out

        rows = render(None, 0)
        with connect(paths.db_path) as c:
            vacancies = c.execute(
                "SELECT id, role, rank, manager_id, opened_ts, opened_reason "
                "FROM vacancies WHERE filled_by IS NULL AND filled_ts IS NULL "
                "ORDER BY rank, opened_ts"
            ).fetchall()
        return templates.TemplateResponse(request, "org.html", _ctx(request, rows=rows, vacancies=[dict(v) for v in vacancies]),
        )

    @app.get("/agent/{agent_id}", response_class=HTMLResponse)
    def agent_view(request: Request, agent_id: str):
        rec = reg.get(agent_id)
        if rec is None:
            raise HTTPException(404, f"no such agent: {agent_id}")
        with connect(paths.db_path) as c:
            turns = c.execute(
                "SELECT id, ts, prompt_tokens, output_tokens, backend, summary "
                "FROM turns WHERE agent_id=? ORDER BY id DESC LIMIT 20",
                (agent_id,),
            ).fetchall()
            kpis = c.execute(
                "SELECT period, metric, value FROM kpis WHERE agent_id=? "
                "ORDER BY period DESC, metric",
                (agent_id,),
            ).fetchall()
            unread = c.execute(
                "SELECT id, ts, sender_id, kind, subject, body FROM messages "
                "WHERE recipient_id=? ORDER BY id DESC LIMIT 20",
                (agent_id,),
            ).fetchall()
        core_path = paths.agent_dir(agent_id) / "core_memory.md"
        core = core_path.read_text(encoding="utf-8") if core_path.exists() else ""
        ep_path = paths.agent_dir(agent_id) / "episodic.sqlite"
        episodic = []
        if ep_path.exists():
            episodic = EpisodicMemory(ep_path).recent(n=10)
        reports = reg.reports_of(agent_id)
        return templates.TemplateResponse(request, "agent.html", _ctx(
                request,
                agent=rec,
                turns=[dict(r) for r in turns],
                kpis=[dict(r) for r in kpis],
                unread=[dict(r) for r in unread],
                core=core,
                episodic=episodic,
                reports=reports,
            ),
        )

    # ---- Work board & Deliverables ----

    def _artifact_store():
        from ..tasks.artifacts import ArtifactStore
        return ArtifactStore(paths.db_path, paths.deliverables_dir)

    def _task_titles(task_ids: list[str]) -> dict[str, str]:
        if not task_ids:
            return {}
        qs = ",".join("?" for _ in task_ids)
        with connect(paths.db_path) as c:
            rows = c.execute(
                f"SELECT id, title FROM tasks WHERE id IN ({qs})", tuple(task_ids)
            ).fetchall()
        return {r["id"]: r["title"] for r in rows}

    @app.get("/tasks", response_class=HTMLResponse)
    def tasks_board(request: Request):
        with connect(paths.db_path) as c:
            rows = c.execute(
                "SELECT t.*, (SELECT COUNT(*) FROM artifacts a WHERE a.task_id=t.id) "
                "AS n_artifacts FROM tasks t ORDER BY t.updated_ts DESC LIMIT 400"
            ).fetchall()
        tasks = [dict(r) for r in rows]
        cols: dict[str, list[dict]] = {
            "open": [], "in_progress": [], "done": [], "abandoned": [],
        }
        for t in tasks:
            cols.setdefault(t["status"], cols["open"]).append(t)
        verified = sum(1 for t in tasks if t.get("evaluator_id") == "verifier:auto")
        stats = {
            "open": len(cols["open"]), "in_progress": len(cols["in_progress"]),
            "done": len(cols["done"]), "abandoned": len(cols["abandoned"]),
            "verified": verified,
            "with_artifacts": sum(1 for t in tasks if t["n_artifacts"]),
        }
        return templates.TemplateResponse(
            request, "tasks.html", _ctx(request, cols=cols, stats=stats))

    @app.get("/task/{task_id}", response_class=HTMLResponse)
    def task_detail(request: Request, task_id: str):
        with connect(paths.db_path) as c:
            row = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise HTTPException(404, f"no such task: {task_id}")
            children = c.execute(
                "SELECT * FROM tasks WHERE parent_id=? ORDER BY created_ts",
                (task_id,),
            ).fetchall()
            parent = None
            if row["parent_id"]:
                parent = c.execute(
                    "SELECT id, title, status FROM tasks WHERE id=?",
                    (row["parent_id"],),
                ).fetchone()
        artifacts = _artifact_store().list(task_id=task_id)
        return templates.TemplateResponse(request, "task.html", _ctx(
            request,
            t=dict(row),
            children=[dict(r) for r in children],
            parent=dict(parent) if parent else None,
            artifacts=artifacts,
        ))

    @app.get("/deliverables", response_class=HTMLResponse)
    def deliverables(request: Request):
        arts = _artifact_store().list(limit=200)
        titles = _task_titles(sorted({a.task_id for a in arts}))
        stats = {
            "files": len(arts),
            "tasks": len({a.task_id for a in arts}),
            "bytes": sum(a.size_bytes for a in arts),
        }
        return templates.TemplateResponse(request, "deliverables.html", _ctx(
            request, artifacts=arts, titles=titles, stats=stats))

    def _artifact_or_404(artifact_id: int):
        store = _artifact_store()
        rec = store.get(artifact_id)
        if rec is None:
            raise HTTPException(404, f"no such artifact: {artifact_id}")
        try:
            fp = store.file_path(rec)
        except ValueError as e:
            raise HTTPException(404, str(e)) from e
        if not fp.is_file():
            raise HTTPException(404, f"artifact file missing on disk: {rec.name}")
        return rec, fp

    @app.get("/artifact/{artifact_id}", response_class=HTMLResponse)
    def artifact_view(request: Request, artifact_id: int):
        from ..tasks.artifacts import is_textual
        rec, fp = _artifact_or_404(artifact_id)
        content = None
        truncated = False
        if is_textual(rec.content_type) or rec.size_bytes == 0:
            raw = fp.read_bytes()[:200_000]
            truncated = rec.size_bytes > 200_000
            content = raw.decode("utf-8", errors="replace")
        titles = _task_titles([rec.task_id])
        return templates.TemplateResponse(request, "artifact.html", _ctx(
            request, a=rec, content=content, truncated=truncated,
            task_title=titles.get(rec.task_id, rec.task_id)))

    @app.get("/artifact/{artifact_id}/download")
    def artifact_download(artifact_id: int):
        from fastapi.responses import FileResponse
        rec, fp = _artifact_or_404(artifact_id)
        return FileResponse(
            fp, filename=Path(rec.name).name,
            media_type=rec.content_type or "application/octet-stream")

    @app.get("/api/v1/tasks/{task_id}/artifacts.zip")
    def artifacts_zip(task_id: str):
        import io
        import zipfile
        from fastapi.responses import Response
        store = _artifact_store()
        arts = store.list(task_id=task_id)
        if not arts:
            raise HTTPException(404, f"no deliverables for task {task_id}")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for a in arts:
                try:
                    fp = store.file_path(a)
                except ValueError:
                    continue
                if fp.is_file():
                    zf.write(fp, arcname=a.name)
        return Response(
            buf.getvalue(), media_type="application/zip",
            headers={"Content-Disposition":
                     f'attachment; filename="{task_id}-deliverables.zip"'})

    # ---- habitat (the real repo) ----

    _HABITAT_FEED_EVENTS = ("habitat.pushed", "habitat.pr.opened",
                            "habitat.pr.merged", "deliverable.published")

    def _habitat_cfg() -> dict:
        from ..agent.repo_tools import habitat_config_dict
        from ..config import CompanyConfig
        return habitat_config_dict(CompanyConfig.load(paths.company_yaml),
                                   paths.db_path)

    def _habitat_view_cfg() -> tuple[dict, bool]:
        """(config-without-secret, has_token) for templates.

        `habitat_config_dict` resolves a token saved in this company's own DB
        (Settings → GitHub Habitat), falling back to `token_env`. The habitat
        page must report on BOTH sources — checking only the env var told a
        founder who saved their token in Settings that no token was set, while
        pushes were in fact authenticating fine. The secret itself never
        reaches a template (same rule as /settings).
        """
        import os as _os
        hc = _habitat_cfg()
        has_token = bool((hc.get("token") or "").strip()
                         or _os.environ.get(hc.get("token_env") or "", ""))
        hc.pop("token", None)
        return hc, has_token

    def _publish_targets() -> list[dict]:
        from ..agent.publish_tools import publish_targets_list
        from ..config import CompanyConfig
        return publish_targets_list(CompanyConfig.load(paths.company_yaml))

    def _habitat_feed(limit: int = 40) -> list[dict]:
        """Pushes, PRs, merges and publishes — the organism's outward acts."""
        with connect(paths.db_path) as c:
            rows = c.execute(
                "SELECT ts, event, actor_id, detail FROM audit_log "
                "WHERE event IN (%s) ORDER BY id DESC LIMIT ?"
                % ",".join("?" for _ in _HABITAT_FEED_EVENTS),
                (*_HABITAT_FEED_EVENTS, limit),
            ).fetchall()
        feed = []
        for r in rows:
            payload = read_audit_payload(r["detail"])
            if not isinstance(payload, dict):
                payload = {}
            feed.append({"ts": r["ts"], "event": r["event"],
                         "actor_id": r["actor_id"], "p": payload})
        return feed

    @app.get("/habitat", response_class=HTMLResponse)
    def habitat(request: Request):
        hc, token_set = _habitat_view_cfg()
        return templates.TemplateResponse(request, "habitat.html", _ctx(
            request, hc=hc, feed=_habitat_feed(),
            token_set=token_set,
            publish_targets=_publish_targets()))

    @app.get("/habitat/copies.partial", response_class=HTMLResponse)
    async def habitat_copies_partial(request: Request):
        """Per-agent working copies — surveyed live, so loaded lazily."""
        from ..agent.repo_tools import repo_name_from_remote, run_git
        hc = _habitat_cfg()
        copies: list[dict] = []
        if hc.get("enabled") and hc.get("remote"):
            repo_name = repo_name_from_remote(hc["remote"])
            for a in reg.all_active():
                repo = paths.workspace_dir(a.id) / repo_name
                if not (repo / ".git").exists():
                    copies.append({"name": a.name, "role": a.role,
                                   "branch": None, "dirty": 0, "error": None})
                    continue
                ok, out = await run_git(
                    ["status", "--porcelain=v1", "--branch"],
                    cwd=repo, timeout=float(hc.get("git_timeout", 120.0)))
                if not ok:
                    copies.append({"name": a.name, "role": a.role,
                                   "branch": None, "dirty": 0,
                                   "error": out.splitlines()[0][:80] if out else "git error"})
                    continue
                lines = out.splitlines()
                branch = lines[0].replace("## ", "") if lines else "?"
                copies.append({"name": a.name, "role": a.role,
                               "branch": branch, "dirty": len(lines) - 1,
                               "error": None})
        return templates.TemplateResponse(
            request, "_habitat_copies.html", {"request": request, "copies": copies})

    @app.get("/habitat/prs.partial", response_class=HTMLResponse)
    async def habitat_prs_partial(request: Request):
        """Open PRs + CI verdicts from the GitHub API — loaded lazily."""
        from ..agent.repo_tools import fetch_check_state, fetch_open_prs
        hc = _habitat_cfg()
        prs, error = [], None
        got = await fetch_open_prs(hc)
        if isinstance(got, str):
            error = got
        else:
            for pr in got:
                verdict = await fetch_check_state(hc, pr["sha"])
                pr["checks"] = (verdict if isinstance(verdict, dict)
                                else {"state": "error", "detail": verdict})
                prs.append(pr)
        # Round-trip state per PR: how many bounded repair attempts are
        # used up, and whether one is running right now.
        max_fix = int(hc.get("max_fix_attempts", 2) or 0)
        with connect(paths.db_path) as c:
            for pr in prs:
                rows = c.execute(
                    "SELECT status FROM tasks WHERE title LIKE ?",
                    (f"[pr#{pr['number']} fix%",)).fetchall()
                pr["fix_attempts"] = len(rows)
                pr["fix_open"] = any(
                    r["status"] in ("open", "in_progress") for r in rows)
        hc.pop("token", None)  # the secret never reaches a template
        return templates.TemplateResponse(
            request, "_habitat_prs.html",
            {"request": request, "prs": prs, "error": error, "hc": hc,
             "max_fix": max_fix})

    @app.get("/habitat/issues.partial", response_class=HTMLResponse)
    async def habitat_issues_partial(request: Request):
        """Open issues (the intake side) — loaded lazily."""
        from ..agent.repo_tools import fetch_issues
        hc = _habitat_cfg()
        issues, error = [], None
        got = await fetch_issues(hc, n=15)
        if isinstance(got, str):
            error = got
        else:
            issues = got
        hc.pop("token", None)  # the secret never reaches a template
        return templates.TemplateResponse(
            request, "_habitat_issues.html",
            {"request": request, "issues": issues, "error": error, "hc": hc})

    # ---- economy (cost ↔ value) ----

    def _economy_view() -> dict:
        from datetime import datetime, timezone
        from ..config import CompanyConfig
        from ..organism.economy import EnergyLedger
        cfg = CompanyConfig.load(paths.company_yaml)
        price = float(getattr(cfg, "price_per_1k_tokens", 0.0) or 0.0)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with connect(paths.db_path) as c:
            tokens_all = c.execute(
                "SELECT COALESCE(SUM(prompt_tokens+output_tokens),0) AS n FROM turns"
            ).fetchone()["n"]
            tokens_today = c.execute(
                "SELECT COALESCE(SUM(prompt_tokens+output_tokens),0) AS n "
                "FROM turns WHERE substr(ts,1,10)=?", (today,)).fetchone()["n"]
            done = c.execute(
                "SELECT COUNT(*) AS n FROM tasks WHERE status='done'"
            ).fetchone()["n"]
            verified = c.execute(
                "SELECT COUNT(*) AS n FROM tasks WHERE status='done' "
                "AND evaluator_id='verifier:auto'").fetchone()["n"]
            shipped_tasks = c.execute(
                "SELECT COUNT(DISTINCT task_id) AS n FROM artifacts"
            ).fetchone()["n"]
            per_agent = c.execute(
                "SELECT t.agent_id, COUNT(*) AS turns, "
                "COALESCE(SUM(t.prompt_tokens+t.output_tokens),0) AS tokens "
                "FROM turns t GROUP BY t.agent_id").fetchall()
            done_by = {
                r["owner_id"]: r["n"] for r in c.execute(
                    "SELECT owner_id, COUNT(*) AS n FROM tasks "
                    "WHERE status='done' AND owner_id IS NOT NULL "
                    "GROUP BY owner_id").fetchall()}
        usage = {r["agent_id"]: {"turns": r["turns"], "tokens": r["tokens"]}
                 for r in per_agent}
        ledger = EnergyLedger(paths.db_path,
                              seed_energy=int(cfg.economy.seed_energy))
        balances = {b.agent_id: b for b in ledger.balances()}
        rows = []
        for a in reg.all_active():
            u = usage.get(a.id, {"turns": 0, "tokens": 0})
            b = balances.get(a.id)
            n_done = int(done_by.get(a.id, 0))
            rows.append({
                "id": a.id, "name": a.name, "role": a.role,
                "turns": u["turns"], "tokens": u["tokens"],
                "done": n_done,
                "tokens_per_done": (u["tokens"] // n_done) if n_done else None,
                "cost": (u["tokens"] / 1000.0 * price) if price else None,
                "balance": (b.balance if b
                            else float(cfg.economy.seed_energy)),
            })
        rows.sort(key=lambda r: -r["tokens"])
        def _usd(tokens: int) -> float | None:
            return round(tokens / 1000.0 * price, 2) if price else None
        return {
            "price": price,
            "economy_enabled": bool(cfg.economy.enabled),
            "tokens_all": tokens_all, "tokens_today": tokens_today,
            "cost_all": _usd(tokens_all), "cost_today": _usd(tokens_today),
            "done": done, "verified": verified, "shipped_tasks": shipped_tasks,
            "tokens_per_done": (tokens_all // done) if done else None,
            "cost_per_done": (round(tokens_all / 1000.0 * price / done, 2)
                              if price and done else None),
            "rows": rows,
        }

    @app.get("/economy", response_class=HTMLResponse)
    def economy(request: Request):
        return templates.TemplateResponse(request, "economy.html", _ctx(
            request, e=_economy_view()))

    @app.get("/api/v1/economy")
    def economy_api():
        e = _economy_view()
        return JSONResponse(e)

    @app.get("/events")
    async def events(request: Request, cycles: int | None = None):
        """Live SSE stream: lifecycle, escalations, deliverables, approvals,
        turns. `cycles` bounds the stream for tests / curl inspection.

        Note for token-auth deployments: EventSource can't set headers, so
        the reverse proxy must inject the bearer (it already does for every
        other request — see Caddyfile).
        """
        from fastapi.responses import StreamingResponse
        from .events import event_stream
        bounded = cycles is not None
        gen = event_stream(
            paths.db_path,
            poll_interval=0.05 if bounded else 2.0,
            cycles=min(max(1, int(cycles)), 20) if bounded else None,
            is_disconnected=request.is_disconnected,
        )
        return StreamingResponse(
            gen, media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ---- Founder ⇄ agent chat ----

    def _chat_partner(with_id: str | None):
        """The agent on the other end: explicit, else highest-ranked (CEO)."""
        if with_id:
            rec = reg.get(with_id)
            if rec is None or rec.status != "active":
                raise HTTPException(404, f"no active agent: {with_id}")
            return rec
        active = reg.all_active()
        if not active:
            raise HTTPException(400, "no active agents to chat with — seed the org first")
        return active[0]

    def _chat_thread(agent_id: str, limit: int = 200) -> list[dict]:
        """Founder↔agent conversation: chat both ways, plus the directives
        and escalations exchanged with this agent, oldest first."""
        with connect(paths.db_path) as c:
            rows = c.execute(
                "SELECT id, ts, sender_id, kind, subject, body FROM messages "
                "WHERE kind IN ('chat', 'directive', 'escalation') AND ("
                "  (sender_id IS NULL AND recipient_id = ?) OR "
                "  (sender_id = ? AND recipient_id IS NULL)"
                ") ORDER BY id DESC LIMIT ?",
                (agent_id, agent_id, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    @app.get("/chat", response_class=HTMLResponse)
    def chat_view(request: Request, with_: str | None = None):
        # FastAPI can't take `with` as a param name; read the raw query key.
        partner = _chat_partner(request.query_params.get("with") or with_)
        return templates.TemplateResponse(request, "chat.html", _ctx(
            request,
            partner=partner,
            thread=_chat_thread(partner.id),
            active_agents=reg.all_active(),
        ))

    @app.get("/chat.partial", response_class=HTMLResponse)
    def chat_partial(request: Request):
        partner = _chat_partner(request.query_params.get("with"))
        return templates.TemplateResponse(request, "_chat_thread.html", _ctx(
            request, partner=partner, thread=_chat_thread(partner.id)))

    @app.post("/control/chat")
    def control_chat(body: str = Form(...), to: str = Form("")):
        from ..bus import MessageBus
        partner = _chat_partner(to or None)
        MessageBus(paths.db_path).send(
            sender_id=None, recipient_id=partner.id, kind="chat", body=body)
        # Speaking to the company wakes it — a first-time founder shouldn't
        # need to know about the scheduler to get an answer. But a deliberate
        # Pause/Shutdown is honoured (respect_halt): the message waits in the
        # inbox rather than silently reviving a company you halted.
        _start_worker(trigger="chat", respect_halt=True)
        return RedirectResponse(f"/chat?with={partner.id}", status_code=303)

    @app.get("/messages", response_class=HTMLResponse)
    def messages(request: Request, kind: str | None = None,
                 agent: str | None = None, n: int = 50):
        clauses, params = [], []
        if kind:
            clauses.append("kind=?"); params.append(kind)
        if agent:
            clauses.append("(sender_id=? OR recipient_id=?)")
            params.extend([agent, agent])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(500, n)))
        with connect(paths.db_path) as c:
            rows = c.execute(
                f"SELECT id, ts, sender_id, recipient_id, kind, subject, body "
                f"FROM messages {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
            kinds = [
                r["kind"] for r in c.execute(
                    "SELECT DISTINCT kind FROM messages WHERE kind IS NOT NULL ORDER BY kind"
                ).fetchall()
            ]
        agents = [
            {"id": a.id, "name": a.name, "role": a.role}
            for a in reg.all_active()
        ]
        return templates.TemplateResponse(request, "messages.html", _ctx(request, msgs=[dict(r) for r in rows], kind=kind, agent=agent,
                                                                          kinds=kinds, agents=agents),
        )

    @app.get("/escalations", response_class=HTMLResponse)
    def escalations(request: Request):
        with connect(paths.db_path) as c:
            # Approval-request notices live on /approvals (deciding is the
            # answer — a chat reply here would approve nothing).
            rows = c.execute(
                "SELECT id, ts, sender_id, subject, body FROM messages "
                "WHERE recipient_id IS NULL AND kind='escalation' "
                "AND subject NOT LIKE 'approval requested:%' "
                "ORDER BY id DESC LIMIT 100"
            ).fetchall()
            # Founder replies (sender NULL) keyed by the escalation they answer,
            # so the page can close the loop: answered → show the decision,
            # unanswered → show a reply box.
            ids = [r["id"] for r in rows]
            replies: dict[int, dict] = {}
            if ids:
                marks = ",".join("?" * len(ids))
                for r in c.execute(
                    f"SELECT in_reply_to, ts, body FROM messages "
                    f"WHERE sender_id IS NULL AND in_reply_to IN ({marks}) "
                    f"ORDER BY id",
                    ids,
                ):
                    replies[r["in_reply_to"]] = {"ts": r["ts"], "body": r["body"]}
        return templates.TemplateResponse(request, "escalations.html", _ctx(request, escs=[dict(r) for r in rows], replies=replies),
        )

    @app.post("/control/escalations/reply")
    def control_escalation_reply(message_id: int = Form(...), body: str = Form(...)):
        """Answer an escalation: send the Founder's decision back to the agent."""
        from ..bus import MessageBus
        if not body.strip():
            raise HTTPException(400, "reply body must not be empty")
        with connect(paths.db_path) as c:
            row = c.execute(
                "SELECT id, sender_id, subject FROM messages "
                "WHERE id=? AND kind='escalation' AND recipient_id IS NULL",
                (message_id,),
            ).fetchone()
        if row is None:
            raise HTTPException(404, f"no such escalation: {message_id}")
        if not row["sender_id"]:
            raise HTTPException(400, "escalation has no sender to reply to")
        subject = (f"Re: {row['subject']}" if row["subject"]
                   else f"Re: escalation #{row['id']}")
        MessageBus(paths.db_path).send(
            sender_id=None, recipient_id=row["sender_id"], kind="directive",
            body=body.strip(), subject=subject, in_reply_to=row["id"],
        )
        # The reply is exactly what the blocked agent is waiting on — under
        # idle-skip nothing else would schedule it until new work arrived.
        _start_worker(trigger="escalation-reply", respect_halt=True)
        return RedirectResponse("/escalations", status_code=303)

    # ---- HITL tool-call approvals ----

    @app.get("/approvals", response_class=HTMLResponse)
    def approvals_view(request: Request):
        """Approve/deny the sensitive tool calls agents have parked.

        This is the dashboard counterpart of `ai-organism approval …`. Without
        it a Founder driving only the dashboard could see (via the toast and
        metrics) that shell.exec / repo.push / a PR was waiting, but had no way
        to grant or refuse it.
        """
        with connect(paths.db_path) as c:
            pending = c.execute(
                "SELECT id, ts, agent_id, tool, args_json, rationale "
                "FROM tool_approvals WHERE status='pending' ORDER BY id DESC "
                "LIMIT 100"
            ).fetchall()
            decided = c.execute(
                "SELECT id, ts, agent_id, tool, args_json, status, decided_ts, "
                "decided_by, decision_note FROM tool_approvals "
                "WHERE status != 'pending' ORDER BY id DESC LIMIT 25"
            ).fetchall()
        return templates.TemplateResponse(request, "approvals.html", _ctx(
            request,
            pending=[dict(r) for r in pending],
            decided=[dict(r) for r in decided],
        ))

    @app.post("/control/approval/decide")
    def control_approval_decide(
        approval_id: int = Form(...),
        decision: str = Form(...),
        note: str = Form(""),
    ):
        """Record a Founder decision on a parked tool call.

        Mirrors the CLI's `_decide_approval`: only a still-pending row is
        actionable, and the write is idempotent (a second submit is a no-op).
        The agent is told the outcome by message — that's what makes it
        schedulable again (idle-skip would otherwise never run an agent whose
        only pending business was this approval) and gives it the exact args
        to re-issue. The worker is nudged awake — but a deliberate halt is
        honoured, so deciding doesn't secretly revive a paused/shut-down
        company.
        """
        from ..util import now_iso, write_audit
        # Accept the natural imperative spellings too — the stored states
        # stay 'approved'/'denied'.
        decision = {"approve": "approved", "deny": "denied",
                    "denied": "denied", "approved": "approved"}.get(decision, decision)
        if decision not in ("approved", "denied"):
            raise HTTPException(400, "decision must be 'approved' or 'denied'")
        decided_now = False
        with connect(paths.db_path) as c:
            row = c.execute(
                "SELECT id, agent_id, tool, status, args_json "
                "FROM tool_approvals WHERE id=?",
                (approval_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(404, f"no such approval: {approval_id}")
            if row["status"] == "pending":
                decided_now = True
                c.execute(
                    "UPDATE tool_approvals SET status=?, decided_ts=?, "
                    "decided_by='founder', decision_note=? WHERE id=?",
                    (decision, now_iso(), note.strip()[:500], approval_id),
                )
                write_audit(
                    c, event=f"approval.{decision}", actor_id=None,
                    payload={"approval_id": approval_id,
                             "agent_id": row["agent_id"],
                             "tool": row["tool"], "note": note.strip()[:200]},
                )
        if decided_now:
            from ..agent.hitl import notify_decision
            from ..bus import MessageBus
            notify_decision(
                bus=MessageBus(paths.db_path), agent_id=row["agent_id"],
                approval_id=approval_id, tool=row["tool"], decision=decision,
                args_json=row["args_json"] or "", note=note,
            )
            _start_worker(trigger="approval", respect_halt=True)
        return RedirectResponse("/approvals", status_code=303)

    @app.get("/audit", response_class=HTMLResponse)
    def audit_view(request: Request, n: int = 100):
        with connect(paths.db_path) as c:
            rows = c.execute(
                "SELECT id, ts, actor_id, event, detail FROM audit_log "
                "ORDER BY id DESC LIMIT ?",
                (max(1, min(500, n)),),
            ).fetchall()
        events = []
        for r in rows:
            payload = read_audit_payload(r["detail"])
            events.append({
                "id": r["id"], "ts": r["ts"], "actor_id": r["actor_id"],
                "event": r["event"],
                "detail": json.dumps(payload, ensure_ascii=False) if isinstance(payload, dict)
                          else (payload or ""),
            })
        return templates.TemplateResponse(request, "audit.html", _ctx(request, events=events),
        )

    # ---- control mutations ----

    @app.post("/control/pause")
    def control_pause():
        ctrl.pause()
        return RedirectResponse("/", status_code=303)

    @app.post("/control/resume")
    def control_resume():
        ctrl.resume()
        return RedirectResponse("/", status_code=303)

    @app.post("/control/shutdown")
    def control_shutdown():
        ctrl.request_shutdown()
        return RedirectResponse("/", status_code=303)

    # ---- background scheduler worker ----

    # The worker runs until Stopped or it cleanly halts on the daily token
    # budget; when it runs out of work it stays alive polling for new
    # directives (--wait-for-work). This large cap is effectively "until
    # stopped".
    _WORKER_TURNS = 1_000_000

    def _worker_status() -> dict:
        from ..agent.recovery import _pid_alive
        pid_s = ctrl.get("worker_pid")
        started = ctrl.get("worker_started_ts")
        running = False
        pid = None
        if pid_s:
            try:
                pid = int(pid_s)
                running = _pid_alive(pid)
            except (TypeError, ValueError):
                running = False
        return {"running": running, "pid": pid if running else None,
                "started": started if running else None}

    def _start_worker(trigger: str = "founder", *, respect_halt: bool = False) -> None:
        """Spawn the scheduler worker unless one is already alive.

        `respect_halt` is set by *implicit* triggers (a chat, a directive, an
        approval): if the Founder has deliberately Paused or requested Shutdown,
        those must not be silently overridden — the message/decision is already
        persisted and will be picked up once the Founder explicitly resumes or
        Starts. The explicit Start button leaves `respect_halt` False, so it
        clears a stale halt as before.
        """
        import subprocess
        import sys
        if _worker_status()["running"]:
            return
        if respect_halt and (ctrl.is_shutdown_requested() or ctrl.is_paused()):
            return
        # Fresh run: clear any stale pause/shutdown so the worker can proceed.
        ctrl.clear_shutdown()
        ctrl.resume()
        env = {**os.environ, "AI_ORGANISM_ROOT": str(paths.root)}
        kwargs: dict = {
            "cwd": str(paths.root), "env": env,
            "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
        }
        if os.name == "nt":
            kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | 0x00000008  # DETACHED_PROCESS
            )
        else:
            kwargs["start_new_session"] = True
        # --wait-for-work: the worker stays alive polling for new directives
        # when the org runs out of work, instead of exiting — Start means
        # "the company is on the clock", not "do one batch".
        proc = subprocess.Popen(
            [sys.executable, "-m", "ai_organism", "run",
             "--turns", str(_WORKER_TURNS), "--wait-for-work"],
            **kwargs,
        )
        from ..util import now_iso, write_audit
        ctrl.set("worker_pid", str(proc.pid))
        ctrl.set("worker_started_ts", now_iso())
        with connect(paths.db_path) as c:
            write_audit(c, event="worker.started", actor_id="founder",
                        payload={"pid": proc.pid, "trigger": trigger})

    @app.post("/control/run/start")
    def control_run_start():
        _start_worker()
        return RedirectResponse("/", status_code=303)

    @app.post("/control/run/stop")
    def control_run_stop():
        # Worker-scoped stop: terminate the recorded process. This does NOT set
        # the company-wide shutdown flag, so the rest of the org's state is
        # untouched. A half-finished turn is reclaimed by crash recovery on the
        # next start (turn_runs / sweep_crashed_turns).
        import signal
        pid_s = ctrl.get("worker_pid")
        pid = None
        if pid_s:
            try:
                pid = int(pid_s)
                os.kill(pid, signal.SIGTERM)
            except (TypeError, ValueError, ProcessLookupError, OSError):
                pass
        ctrl.set("worker_pid", None)
        ctrl.set("worker_started_ts", None)
        with connect(paths.db_path) as c:
            from ..util import write_audit
            write_audit(c, event="worker.stopped", actor_id="founder",
                        payload={"pid": pid})
        return RedirectResponse("/", status_code=303)

    @app.post("/control/directive")
    def control_directive(body: str = Form(...), to: str = Form("")):
        from ..bus import MessageBus
        bus = MessageBus(paths.db_path)
        _ensure_org_seeded()
        active = reg.all_active()
        recipient = to or (active[0].id if active else None)
        if recipient is None:
            raise HTTPException(400, "no active agents to send a directive to")
        bus.send(sender_id=None, recipient_id=recipient, kind="directive",
                 body=body, subject="Founder directive")
        _start_worker(trigger="directive", respect_halt=True)
        return RedirectResponse("/messages?kind=directive", status_code=303)

    # ---- LLM provider settings ----

    def _mask_key(key: str) -> str:
        if not key:
            return ""
        if len(key) <= 8:
            return "•" * len(key)
        return f"{key[:3]}…{key[-4:]}"

    def _keyring_available() -> bool:
        from ..llm.settings import _keyring
        return _keyring() is not None

    def _tier_key_status(provider_id: str, saved) -> dict:
        """How a tier on `provider_id` would find its key right now."""
        from ..llm.providers import get_provider
        from ..llm.settings import load_provider_key
        p = get_provider(provider_id)
        if p is None or not p.requires_key:
            return {"status": "none", "env": ""}
        if saved and saved.provider == p.id and saved.api_key:
            return {"status": "default", "env": p.key_env}
        if load_provider_key(paths.db_path, p.id):
            return {"status": "saved", "env": p.key_env}
        if p.key_env and os.environ.get(p.key_env, ""):
            return {"status": "env", "env": p.key_env}
        return {"status": "missing", "env": p.key_env}

    @app.get("/settings", response_class=HTMLResponse)
    def settings_view(request: Request):
        from ..config import CompanyConfig
        from ..llm.providers import PROVIDERS
        from ..llm.settings import (load_llm_settings, local_programs_allowed,
                                    resolve_backend)
        cfg = CompanyConfig.load(paths.company_yaml)
        saved = load_llm_settings(paths.db_path)
        resolved = resolve_backend(paths.db_path, default_backend=cfg.default_backend)
        providers = [
            {
                "id": p.id, "label": p.label, "kind": p.kind,
                "default_model": p.default_model, "base_url": p.base_url,
                "requires_key": p.requires_key, "docs_url": p.docs_url,
                "notes": p.notes, "suggested_models": p.suggested_models,
                "key_env": p.key_env,
            }
            for p in PROVIDERS.values()
            if p.kind != "cli" or local_programs_allowed(paths.db_path)
        ]
        tiers = [
            {
                "name": t.name, "provider": t.provider, "model": t.model,
                "base_url": t.base_url, "max_rank": t.max_rank,
                "cost_multiplier": t.cost_multiplier,
            }
            for t in sorted((cfg.model_tiers or []), key=lambda t: t.max_rank)
        ]
        key_status = {p["id"]: _tier_key_status(p["id"], saved) for p in providers}
        from ..agent.repo_tools import GITHUB_TOKEN_PROVIDER, habitat_config_dict
        from ..llm.settings import load_provider_key
        hab = habitat_config_dict(cfg, paths.db_path)
        if load_provider_key(paths.db_path, GITHUB_TOKEN_PROVIDER):
            gh_token_status = "saved"
        elif os.environ.get(hab.get("token_env") or "", ""):
            gh_token_status = "env"
        else:
            gh_token_status = "missing"
        hab.pop("token", None)  # never hand the secret to the template
        return templates.TemplateResponse(request, "settings.html", _ctx(
            request,
            company=_company_name(),
            providers=providers,
            saved=saved,
            # Unconfigured → preselect Gemini: the free-tier on-ramp the
            # setup guide recommends.
            current_provider=(saved.provider if saved
                              else (resolved.provider.id or "gemini")),
            current_model=(saved.model if saved and saved.model else resolved.model),
            current_base_url=(saved.base_url if saved and saved.base_url else ""),
            masked_key=_mask_key(saved.api_key) if saved else "",
            key_from_env=(not (saved and saved.api_key)) and bool(resolved.api_key),
            key_location=(saved.key_location if saved else ""),
            keyring_available=_keyring_available(),
            resolved=resolved,
            tiers=tiers,
            tier_key_status=key_status,
            company_name=cfg.name,
            company_mission=getattr(cfg, "mission", "") or "",
            habitat=hab,
            gh_token_status=gh_token_status,
            gh_token_env=hab.get("token_env") or "GITHUB_TOKEN",
            budget_tokens=int(getattr(cfg, "tokens_per_day_global", 0) or 0),
            budget_price=float(getattr(cfg, "price_per_1k_tokens", 0.0) or 0.0),
            publish_targets=[
                {"name": t.name, "kind": t.kind,
                 "dest": (t.path if t.kind == "folder" else t.url),
                 "trusted": bool(t.trusted)}
                for t in (cfg.publish_targets or [])
            ],
        ))

    @app.post("/control/llm")
    def control_llm(
        provider: str = Form(...),
        model: str = Form(""),
        base_url: str = Form(""),
        api_key: str = Form(""),
    ):
        from ..llm.providers import get_provider
        from ..llm.settings import save_llm_settings
        if get_provider(provider) is None:
            raise HTTPException(400, f"unknown provider: {provider!r}")
        # Empty api_key means "leave the saved key unchanged".
        key_arg = api_key if api_key.strip() else None
        save_llm_settings(
            paths.db_path, provider=provider, model=model.strip(),
            base_url=base_url.strip(), api_key=key_arg, updated_by="founder",
        )
        return RedirectResponse("/settings?saved=1", status_code=303)

    @app.post("/control/llm/test", response_class=HTMLResponse)
    async def control_llm_test(request: Request):
        """Build the currently-saved backend and do a tiny live completion."""
        from ..config import CompanyConfig
        from ..llm.gateway import LLMRequest, build_backend_from_resolved
        from ..llm.settings import resolve_backend
        cfg = CompanyConfig.load(paths.company_yaml)
        resolved = resolve_backend(paths.db_path, default_backend=cfg.default_backend)
        ok, detail = True, ""
        try:
            backend = build_backend_from_resolved(resolved)
            resp = await backend.complete(LLMRequest(
                system="You are a connectivity check. Reply with the word: ok",
                messages=[{"role": "user", "content": "ping"}],
                # Thinking models (e.g. Gemini 3) spend budget on reasoning
                # before the first visible token — 16 would read back empty.
                max_tokens=256, temperature=0.0,
            ))
            # Strip tool_call markup so backends that emit it don't dump raw
            # internals into the status line.
            from ..agent.tools import strip_tool_calls
            preview = strip_tool_calls(resp.text or "").strip()[:120] or "(connected)"
            detail = (f"Connected to {resolved.provider.label} "
                      f"(model {resolved.model}). Reply: {preview}")
        except Exception as e:  # noqa: BLE001
            ok = False
            detail = f"{type(e).__name__}: {e}"
        cls = "pill-ok" if ok else "pill-danger"
        icon = "✓" if ok else "✗"
        from markupsafe import escape
        return HTMLResponse(
            f'<span class="pill {cls}">{icon} '
            f'{"Success" if ok else "Failed"}</span> '
            f'<span class="muted">{escape(detail)}</span>'
        )

    @app.post("/control/llm/models")
    async def control_llm_models(
        provider: str = Form(...),
        base_url: str = Form(""),
        api_key: str = Form(""),
    ):
        """Live-list models for the (possibly unsaved) provider selection.

        Never bubbles a raw transport error to the UI: a missing key answers
        `need_key` without touching the network, and provider/network failures
        come back as one human sentence — always with the curated model
        suggestions so the datalist stays useful either way.
        """
        import httpx

        from ..llm.models import list_models
        from ..llm.providers import get_provider
        from ..llm.settings import resolve_for_form
        p = get_provider(provider)
        if p is None:
            raise HTTPException(400, f"unknown provider: {provider!r}")
        resolved = resolve_for_form(
            paths.db_path, provider, base_url.strip(), api_key.strip()
        )
        fallback = list(p.suggested_models or [])
        if p.requires_key and not resolved.api_key:
            return {"ok": False, "need_key": True,
                    "error": f"{p.label} needs an API key to list models",
                    "models": fallback}
        try:
            models = await list_models(resolved)
            return {"ok": True, "models": models}
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            if code in (401, 403):
                msg = (f"{p.label} rejected the key (HTTP {code}) — "
                       "check it and try again")
            elif code == 404:
                msg = (f"nothing answers at {resolved.base_url or p.base_url} "
                       "(HTTP 404) — check the base URL")
            else:
                msg = f"{p.label} answered HTTP {code}"
            return {"ok": False, "error": msg, "models": fallback}
        except httpx.HTTPError:
            where = resolved.base_url or p.base_url or p.label
            return {"ok": False, "error": f"couldn't reach {where}",
                    "models": fallback}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}",
                    "models": fallback}

    def _patch_company_yaml(mutate) -> None:
        """Round-trip company.yaml through one mutation. Comments are
        normalized away, as everywhere the dashboard writes config."""
        import yaml
        data = yaml.safe_load(paths.company_yaml.read_text(encoding="utf-8")) or {}
        mutate(data)
        from ..config import write_company_yaml
        write_company_yaml(paths.company_yaml, data)

    @app.post("/control/tiers")
    async def control_tiers(request: Request):
        """Save the Model Tiers form: per-provider keys → DB, tiers → company.yaml.

        The form posts parallel arrays, one entry per tier row. An empty
        submission (no rows) clears `model_tiers` — every rank falls back to
        the default provider above.
        """
        from urllib.parse import quote

        from ..llm.providers import get_provider
        from ..llm.settings import save_provider_key
        from ..util import write_audit

        form = await request.form()
        names = form.getlist("tier_name")
        provs = form.getlist("tier_provider")
        models = form.getlist("tier_model")
        ranks = form.getlist("tier_max_rank")
        costs = form.getlist("tier_cost")
        keys = form.getlist("tier_key")
        burls = form.getlist("tier_base_url")

        def _fail(msg: str):
            return RedirectResponse(
                f"/settings?tiers_err={quote(msg)}#tiers", status_code=303)

        tiers: list[dict] = []
        seen: set[str] = set()
        for i in range(len(names)):
            name = (names[i] or "").strip()
            provider = (provs[i] if i < len(provs) else "").strip().lower()
            model = (models[i] if i < len(models) else "").strip()
            rank_s = (ranks[i] if i < len(ranks) else "").strip()
            cost_s = (costs[i] if i < len(costs) else "").strip()
            base_url = (burls[i] if i < len(burls) else "").strip()
            key = (keys[i] if i < len(keys) else "").strip()
            if not name and not model and not key:
                continue  # a row the user added and left untouched
            if not name:
                return _fail(f"Tier {i + 1} needs a name.")
            if name.lower() in seen:
                return _fail(f"Duplicate tier name {name!r} — names must be unique.")
            seen.add(name.lower())
            if get_provider(provider) is None:
                return _fail(f"Tier {name!r}: unknown provider {provider!r}.")
            try:
                max_rank = int(rank_s or 10)
            except ValueError:
                return _fail(f"Tier {name!r}: 'up to rank' must be a number.")
            if not 1 <= max_rank <= 10:
                return _fail(f"Tier {name!r}: 'up to rank' must be between 1 and 10.")
            try:
                cost = float(cost_s or 1.0)
            except ValueError:
                return _fail(f"Tier {name!r}: energy multiplier must be a number.")
            if cost < 0:
                return _fail(f"Tier {name!r}: energy multiplier cannot be negative.")
            if key:
                save_provider_key(paths.db_path, provider=provider,
                                  api_key=key, updated_by="founder")
            tiers.append({
                "name": name, "provider": provider, "model": model,
                "base_url": base_url, "max_rank": max_rank,
                "cost_multiplier": cost,
            })

        tiers.sort(key=lambda t: t["max_rank"])

        def _set_tiers(data: dict) -> None:
            if tiers:
                data["model_tiers"] = tiers
            else:
                data.pop("model_tiers", None)

        _patch_company_yaml(_set_tiers)
        with connect(paths.db_path) as c:
            try:
                write_audit(
                    c, event="llm.tiers.updated", actor_id="founder",
                    payload={"tiers": [
                        {k: t[k] for k in ("name", "provider", "model", "max_rank")}
                        for t in tiers
                    ]},
                )
            except Exception:
                pass
        return RedirectResponse("/settings?tiers_saved=1#tiers", status_code=303)

    @app.post("/control/company")
    def control_company(name: str = Form(...), mission: str = Form("")):
        """Save the company's identity (name + mission) from the dashboard."""
        name = name.strip()[:60]
        if not name:
            raise HTTPException(400, "company name cannot be empty")
        mission = mission.strip()[:400]

        def _set(data: dict) -> None:
            data["name"] = name
            if mission:
                data["mission"] = mission
            else:
                data.pop("mission", None)

        _patch_company_yaml(_set)
        return RedirectResponse("/settings?company_saved=1#company", status_code=303)

    @app.post("/control/budgets")
    def control_budgets(tokens_per_day: str = Form(""), price_per_1k: str = Form("")):
        """Save the energy economy: daily token budget + $/1k tokens."""
        from urllib.parse import quote

        from ..util import write_audit

        def _fail(msg: str):
            return RedirectResponse(
                f"/settings?budgets_err={quote(msg)}#budgets", status_code=303)

        try:
            tokens = int(float(tokens_per_day.strip() or 0))
            price = float(price_per_1k.strip() or 0)
        except ValueError:
            return _fail("Budget and price must be numbers.")
        if tokens < 0 or price < 0:
            return _fail("Budget and price cannot be negative.")

        def _set(data: dict) -> None:
            if tokens:
                data["tokens_per_day_global"] = tokens
            else:
                data.pop("tokens_per_day_global", None)
            if price:
                data["price_per_1k_tokens"] = price
            else:
                data.pop("price_per_1k_tokens", None)

        _patch_company_yaml(_set)
        with connect(paths.db_path) as c:
            try:
                write_audit(c, event="config.budgets", actor_id="founder",
                            payload={"tokens_per_day_global": tokens,
                                     "price_per_1k_tokens": price})
            except Exception:
                pass
        return RedirectResponse("/settings?budgets_saved=1#budgets", status_code=303)

    @app.post("/control/publish")
    async def control_publish(request: Request):
        """Save publish targets: where `task.publish` may ship deliverables.

        Parallel arrays, one entry per row (same pattern as /control/tiers).
        An empty submission clears `publish_targets`. Marking a webhook
        trusted here is the Founder's standing consent to post to it.
        """
        from urllib.parse import quote

        from ..util import write_audit

        form = await request.form()
        names = form.getlist("pub_name")
        kinds = form.getlist("pub_kind")
        dests = form.getlist("pub_dest")
        trusts = form.getlist("pub_trusted")

        def _fail(msg: str):
            return RedirectResponse(
                f"/settings?publish_err={quote(msg)}#publish", status_code=303)

        targets: list[dict] = []
        seen: set[str] = set()
        for i in range(len(names)):
            name = (names[i] or "").strip()
            kind = (kinds[i] if i < len(kinds) else "folder").strip() or "folder"
            dest = (dests[i] if i < len(dests) else "").strip()
            trusted = (trusts[i] if i < len(trusts) else "0") == "1"
            if not name and not dest:
                continue  # a row the user added and left untouched
            if not name:
                return _fail(f"Target {i + 1} needs a name.")
            if name.lower() in seen:
                return _fail(f"Duplicate target name {name!r} — names must be unique.")
            seen.add(name.lower())
            if kind not in ("folder", "webhook"):
                return _fail(f"Target {name!r}: kind must be folder or webhook.")
            if not dest:
                return _fail(f"Target {name!r} needs a "
                             f"{'folder path' if kind == 'folder' else 'URL'}.")
            if kind == "webhook" and not dest.startswith("https://"):
                return _fail(f"Target {name!r}: webhook URLs must use https://.")
            t = {"name": name, "kind": kind}
            if kind == "folder":
                t["path"] = dest
            else:
                t["url"] = dest
                t["trusted"] = trusted
            targets.append(t)

        def _set(data: dict) -> None:
            # The UI doesn't cover advanced per-target keys (token_env,
            # max_inline_bytes) — deliberately: on a shared host, letting the
            # form name arbitrary env vars would leak server env into
            # visitor-controlled webhooks. Preserve them from yaml by name.
            old = {t.get("name"): t for t in (data.get("publish_targets") or [])
                   if isinstance(t, dict)}
            for t in targets:
                prev = old.get(t["name"]) or {}
                for k in ("token_env", "max_inline_bytes"):
                    if k in prev:
                        t[k] = prev[k]
            if targets:
                data["publish_targets"] = targets
            else:
                data.pop("publish_targets", None)

        _patch_company_yaml(_set)
        with connect(paths.db_path) as c:
            try:
                write_audit(c, event="config.publish_targets", actor_id="founder",
                            payload={"targets": [
                                {"name": t["name"], "kind": t["kind"],
                                 "trusted": t.get("trusted", False)}
                                for t in targets
                            ]})
            except Exception:
                pass
        return RedirectResponse("/settings?publish_saved=1#publish", status_code=303)

    @app.post("/control/habitat")
    def control_habitat(
        enabled: str = Form("0"),
        remote: str = Form(""),
        github_repo: str = Form(""),
        token: str = Form(""),
        default_branch: str = Form("main"),
        branch_prefix: str = Form("aiorg/"),
        allow_push: str = Form("1"),
        allow_merge: str = Form("0"),
        max_fix_attempts: str = Form("2"),
    ):
        """Save the GitHub habitat: repo settings → company.yaml, token → the
        company's own secret store (never yaml, never env)."""
        from urllib.parse import quote

        from ..agent.repo_tools import GITHUB_TOKEN_PROVIDER
        from ..llm.settings import save_provider_key
        from ..util import write_audit

        def _fail(msg: str):
            return RedirectResponse(
                f"/settings?habitat_err={quote(msg)}#habitat", status_code=303)

        on = enabled == "1"
        remote = remote.strip()
        github_repo = github_repo.strip().strip("/")
        if on and not remote:
            return _fail("A repository URL (or local path) is required to "
                         "enable the habitat.")
        if remote.startswith("http") and not remote.startswith("https://"):
            return _fail("Repository URLs must use https://.")
        if github_repo and not re.fullmatch(r"[\w.-]+/[\w.-]+", github_repo):
            return _fail("GitHub repo must look like owner/repo.")
        try:
            fixes = max(0, int(max_fix_attempts or "2"))
        except ValueError:
            return _fail("Max repair attempts must be a number.")
        branch = (default_branch.strip() or "main")[:80]
        prefix = (branch_prefix.strip() or "aiorg/")[:40]

        if token.strip():
            save_provider_key(paths.db_path, provider=GITHUB_TOKEN_PROVIDER,
                              api_key=token.strip(), updated_by="founder")

        def _set(data: dict) -> None:
            hab = dict(data.get("habitat") or {})  # keep unmanaged keys
            hab.update({
                "enabled": on, "remote": remote, "github_repo": github_repo,
                "default_branch": branch, "branch_prefix": prefix,
                "allow_push": allow_push == "1",
                "allow_merge": allow_merge == "1",
                "max_fix_attempts": fixes,
            })
            data["habitat"] = hab

        _patch_company_yaml(_set)
        if on:
            # Role files from an older release may predate the habitat tools;
            # without repo.* grants every agent hits "permission denied".
            from ..bootstrap import sync_default_role_tools
            sync_default_role_tools(paths.roles_dir)
        with connect(paths.db_path) as c:
            try:
                write_audit(
                    c, event="habitat.settings.updated", actor_id="founder",
                    payload={"enabled": on, "remote": remote,
                             "github_repo": github_repo,
                             "allow_push": allow_push == "1",
                             "allow_merge": allow_merge == "1",
                             "token_set": bool(token.strip())},
                )
            except Exception:
                pass
        return RedirectResponse("/settings?habitat_saved=1#habitat", status_code=303)

    @app.post("/control/habitat/test", response_class=HTMLResponse)
    async def control_habitat_test():
        """Live-check the saved habitat: can the GitHub API see the repo with
        the credentials this company would actually use?"""
        from markupsafe import escape

        from ..agent.repo_tools import _api_headers, habitat_config_dict
        from ..config import CompanyConfig
        hab = habitat_config_dict(CompanyConfig.load(paths.company_yaml),
                                  paths.db_path)

        def _pill(ok: bool, detail: str) -> HTMLResponse:
            cls = "pill-ok" if ok else "pill-danger"
            icon = "✓" if ok else "✗"
            return HTMLResponse(
                f'<span class="pill {cls}">{icon} '
                f'{"Success" if ok else "Failed"}</span> '
                f'<span class="muted">{escape(detail)}</span>')

        if not hab.get("enabled") or not (hab.get("remote") or "").strip():
            return _pill(False, "Save the habitat (enabled, with a repository "
                                "URL) before testing.")
        gh_repo = (hab.get("github_repo") or "").strip()
        if not gh_repo:
            return _pill(True, "git-only mode: no GitHub API to test — the git "
                               "loop will work if the remote is reachable.")
        try:
            import httpx
            api = (hab.get("api_base") or "https://api.github.com").rstrip("/")
            async with httpx.AsyncClient(timeout=15.0) as client:
                r = await client.get(f"{api}/repos/{gh_repo}",
                                     headers=_api_headers(hab))
                # The repo's `permissions` field reflects the *user's* rights,
                # not the token's grants — a fine-grained token without the
                # Contents permission still reads "can push" there while every
                # git clone/push fails. Probe Contents directly.
                rc = await client.get(f"{api}/repos/{gh_repo}/contents/",
                                      headers=_api_headers(hab))
            if r.status_code == 200 and rc.status_code == 403:
                return _pill(False,
                             "The token reaches the repo but lacks the "
                             "Contents permission, so agents can't clone or "
                             "push. Edit the token on GitHub: Repository "
                             "permissions → Contents → Read and write.")
            if r.status_code == 200:
                data = r.json()
                perms = data.get("permissions") or {}
                push = "can push" if perms.get("push") else "read-only"
                return _pill(True, f"Connected to {data.get('full_name', gh_repo)} "
                                   f"({push}, default branch "
                                   f"{data.get('default_branch', '?')}).")
            if r.status_code in (401, 403):
                return _pill(False, "GitHub refused the token (HTTP "
                                    f"{r.status_code}) — paste a valid token "
                                    "with repo access and save again.")
            if r.status_code == 404:
                return _pill(False, f"{gh_repo} not found — private repos need "
                                    "a token that can see them.")
            return _pill(False, f"GitHub answered HTTP {r.status_code}.")
        except Exception as e:  # noqa: BLE001
            return _pill(False, f"{type(e).__name__}: {e}")

    # ---- onboarding: the /welcome guided setup ----
    #
    # Three skippable steps for a brand-new company, tuned for the fastest
    # possible first success: 1 Brain (paste one free Gemini key; every other
    # provider lives in Settings) -> 2 Habitat (optional GitHub repo) ->
    # 3 Launch (name it, send the first directive, org auto-seeds, worker
    # starts). Every save flows through the same code paths as Settings.

    def _welcome_err(step: int, msg: str) -> RedirectResponse:
        from urllib.parse import quote
        return RedirectResponse(
            f"/welcome?step={step}&err={quote(msg)}", status_code=303)

    @app.get("/welcome", response_class=HTMLResponse)
    def welcome(request: Request, step: int = 1):
        from ..agent.repo_tools import GITHUB_TOKEN_PROVIDER, habitat_config_dict
        from ..config import CompanyConfig
        from ..llm.providers import get_provider
        from ..llm.settings import (load_llm_settings, load_provider_key,
                                    resolve_backend)
        if not (ctrl.get(_OB_KEY) or ""):
            ctrl.set(_OB_KEY, "started")
        step = max(1, min(3, step))
        cfg = CompanyConfig.load(paths.company_yaml)
        saved = load_llm_settings(paths.db_path)
        resolved = resolve_backend(paths.db_path,
                                   default_backend=cfg.default_backend)
        gemini = get_provider("gemini")
        hab = habitat_config_dict(cfg, paths.db_path)
        hab.pop("token", None)  # never hand the secret to the template
        gh_token_saved = bool(
            load_provider_key(paths.db_path, GITHUB_TOKEN_PROVIDER))
        with connect(paths.db_path) as c:
            n_directives = c.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE kind='directive'"
            ).fetchone()["n"]
        return templates.TemplateResponse(request, "onboarding.html", _ctx(
            request,
            company=_company_name(),
            step=step,
            gemini_model=(gemini.default_model if gemini else ""),
            llm_saved=bool(saved),
            llm_ready=bool(resolved.provider.id) and (
                bool(resolved.api_key) or not resolved.provider.requires_key),
            resolved=resolved,
            masked_key=_mask_key(saved.api_key) if saved else "",
            habitat=hab,
            habitat_on=bool(hab.get("enabled")),
            gh_token_saved=gh_token_saved,
            n_directives=n_directives,
            company_name=cfg.name,
            err=request.query_params.get("err", ""),
            ok=request.query_params.get("ok", ""),
        ))

    @app.post("/welcome/llm")
    async def welcome_llm(
        api_key: str = Form(""),
        provider: str = Form("gemini"),
        model: str = Form(""),
    ):
        """Save the provider (Gemini by default), then prove it works with
        one tiny live call."""
        from ..config import CompanyConfig
        from ..llm.gateway import LLMRequest, build_backend_from_resolved
        from ..llm.providers import get_provider
        from ..llm.settings import resolve_backend, save_llm_settings
        if get_provider(provider) is None:
            return _welcome_err(1, f"Unknown provider: {provider!r}")
        save_llm_settings(
            paths.db_path, provider=provider, model=model.strip(),
            base_url="",
            api_key=(api_key if api_key.strip() else None),
            updated_by="founder",
        )
        cfg = CompanyConfig.load(paths.company_yaml)
        resolved = resolve_backend(paths.db_path,
                                   default_backend=cfg.default_backend)
        try:
            backend = build_backend_from_resolved(resolved)
            # Thinking models (e.g. Gemini 3) spend budget on reasoning
            # before the first visible token - 16 would read back empty.
            await backend.complete(LLMRequest(
                system="You are a connectivity check. Reply with the word: ok",
                messages=[{"role": "user", "content": "ping"}],
                max_tokens=256, temperature=0.0,
            ))
        except Exception as e:  # noqa: BLE001 - saved anyway; show why the test failed
            reason = str(e).splitlines()[0][:200] if str(e) else type(e).__name__
            return _welcome_err(
                1, f"The key didn't work - {reason} "
                   "Double-check it and try again.")
        return RedirectResponse("/welcome?step=2&ok=llm", status_code=303)

    @app.post("/welcome/habitat")
    async def welcome_habitat(
        remote: str = Form(""),
        github_repo: str = Form(""),
        token: str = Form(""),
    ):
        """Connect the GitHub habitat with safe defaults (the full knob set
        lives in Settings), then live-check the repo is reachable."""
        from ..agent.repo_tools import (GITHUB_TOKEN_PROVIDER, _api_headers,
                                        habitat_config_dict)
        from ..config import CompanyConfig
        from ..llm.settings import save_provider_key
        from ..util import write_audit

        remote = remote.strip()
        github_repo = github_repo.strip().strip("/")
        if not remote and github_repo:
            remote = f"https://github.com/{github_repo}.git"
        if not remote:
            return _welcome_err(2, "Paste the repository as owner/repo (or a URL).")
        if remote.startswith("http") and not remote.startswith("https://"):
            return _welcome_err(2, "Repository URLs must use https://.")
        if github_repo and not re.fullmatch(r"[\w.-]+/[\w.-]+", github_repo):
            return _welcome_err(2, "GitHub repo must look like owner/repo.")
        if token.strip():
            save_provider_key(paths.db_path, provider=GITHUB_TOKEN_PROVIDER,
                              api_key=token.strip(), updated_by="founder")

        def _set(data: dict) -> None:
            hab = dict(data.get("habitat") or {})  # keep unmanaged keys
            hab.update({"enabled": True, "remote": remote,
                        "github_repo": github_repo})
            hab.setdefault("default_branch", "main")
            hab.setdefault("branch_prefix", "aiorg/")
            hab.setdefault("allow_push", True)
            hab.setdefault("allow_merge", False)
            hab.setdefault("max_fix_attempts", 2)
            data["habitat"] = hab

        _patch_company_yaml(_set)
        # Role files from an older release may predate the habitat tools;
        # without repo.* grants every agent hits "permission denied".
        from ..bootstrap import sync_default_role_tools
        sync_default_role_tools(paths.roles_dir)
        with connect(paths.db_path) as c:
            try:
                write_audit(
                    c, event="habitat.settings.updated", actor_id="founder",
                    payload={"enabled": True, "remote": remote,
                             "github_repo": github_repo, "via": "welcome",
                             "token_set": bool(token.strip())},
                )
            except Exception:
                pass
        if github_repo:
            try:
                import httpx
                hab = habitat_config_dict(
                    CompanyConfig.load(paths.company_yaml), paths.db_path)
                api = (hab.get("api_base") or "https://api.github.com").rstrip("/")
                async with httpx.AsyncClient(timeout=15.0) as client:
                    r = await client.get(f"{api}/repos/{github_repo}",
                                         headers=_api_headers(hab))
                    rc = await client.get(
                        f"{api}/repos/{github_repo}/contents/",
                        headers=_api_headers(hab))
                if r.status_code in (401, 403):
                    return _welcome_err(
                        2, "Saved, but GitHub refused the token (HTTP "
                           f"{r.status_code}) - check it grants Contents and "
                           "Pull requests on this repository.")
                if r.status_code == 404:
                    return _welcome_err(
                        2, f"Saved, but {github_repo} wasn't found - private "
                           "repos need a token that can see them.")
                # The repo's `permissions` field reflects the user's rights,
                # not the token's grants — probe Contents directly or a token
                # missing it "passes" here and every git clone/push fails.
                if r.status_code == 200 and rc.status_code == 403:
                    return _welcome_err(
                        2, "Saved, but the token lacks the Contents "
                           "permission, so agents can't clone or push. Edit "
                           "it on GitHub: Repository permissions - Contents - "
                           "Read and write.")
            except Exception:  # noqa: BLE001 - network check is best-effort
                pass
        return RedirectResponse("/welcome?step=3&ok=habitat", status_code=303)

    @app.post("/welcome/launch")
    def welcome_launch(name: str = Form(""), body: str = Form("")):
        """Finish setup: optionally rename the company, auto-hire the default
        org, send the first directive, start the worker, mark the guide done."""
        from ..bus import MessageBus
        name = name.strip()[:60]
        if name and name != _company_name():
            def _set(data: dict) -> None:
                data["name"] = name
            _patch_company_yaml(_set)
        _ensure_org_seeded()
        body = body.strip()
        if body:
            active = reg.all_active()
            if not active:
                return _welcome_err(
                    3, "Couldn't hire the default org - check config/roles/.")
            MessageBus(paths.db_path).send(
                sender_id=None, recipient_id=active[0].id, kind="directive",
                body=body, subject="Founder directive")
            _start_worker(trigger="welcome", respect_halt=True)
        ctrl.set(_OB_KEY, "done")
        return RedirectResponse("/", status_code=303)

    @app.post("/welcome/done")
    def welcome_done():
        ctrl.set(_OB_KEY, "done")
        return RedirectResponse("/", status_code=303)

    # ---- federation HTTP API ----

    @app.post("/api/v1/federation/ping")
    def federation_ping(request: Request):
        from ..org.federation import authenticate
        peer = authenticate(paths.db_path, request.headers.get("authorization"))
        if peer is None:
            raise HTTPException(401, "invalid or missing bearer token")
        return {"ok": True, "name": _company_name(), "peer": peer.name}

    @app.post("/api/v1/federation/directive")
    async def federation_directive(request: Request):
        from ..bus import MessageBus
        from ..config import CompanyConfig
        from ..org.federation import authenticate_request, receive_directive
        try:
            cfg = CompanyConfig.load(paths.company_yaml)
            hmac_required = bool(getattr(cfg, "federation_hmac_required", False))
            max_body = int(getattr(cfg, "federation_max_body_bytes", 64 * 1024))
        except Exception:
            hmac_required = False
            max_body = 64 * 1024
        raw = await request.body()
        peer, why = authenticate_request(
            db_path=paths.db_path,
            auth_header=request.headers.get("authorization"),
            raw_body=raw,
            sig_header=request.headers.get("x-ai-organism-signature"),
            nonce_header=request.headers.get("x-ai-organism-nonce"),
            ts_header=request.headers.get("x-ai-organism-timestamp"),
            hmac_required=hmac_required,
            max_body_bytes=max_body,
        )
        if peer is None:
            with connect(paths.db_path) as c:
                from ..util import write_audit
                write_audit(c, event="federation.error", actor_id=None,
                            payload={"reason": why,
                                     "endpoint": "directive"})
            # Map all auth failures to 401 to avoid disclosing detail; rate
            # limits map to 429.
            if "rate-limited" in why:
                raise HTTPException(429, "rate-limited")
            if "body too large" in why:
                raise HTTPException(413, "payload too large")
            raise HTTPException(401, why)
        try:
            import json as _json
            body_json = _json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            raise HTTPException(400, "invalid json body")
        body = (body_json or {}).get("body") or ""
        subject = (body_json or {}).get("subject")
        if not body:
            raise HTTPException(400, "missing body")
        bus = MessageBus(paths.db_path)
        request_id, message_id = receive_directive(
            db_path=paths.db_path, peer=peer, body=body,
            subject=subject, bus=bus,
        )
        return {"accepted": True, "request_id": request_id,
                "message_id": message_id}

    @app.get("/api/v1/federation/result/{request_id}")
    def federation_result(request_id: str, request: Request):
        from ..org.federation import authenticate, lookup_result
        peer = authenticate(paths.db_path, request.headers.get("authorization"))
        if peer is None:
            raise HTTPException(401, "invalid or missing bearer token")
        return lookup_result(db_path=paths.db_path, request_id=request_id, peer=peer)

    @app.get("/healthz")
    def healthz():
        try:
            with connect(paths.db_path) as c:
                c.execute("SELECT 1").fetchone()
            return {"ok": True}
        except Exception as exc:  # pragma: no cover - defensive
            raise HTTPException(503, f"db unavailable: {exc}")

    @app.get("/metrics")
    def metrics(request: Request):
        # Plain-text Prometheus exposition. Lightweight counters/gauges from SQLite.
        with connect(paths.db_path) as c:
            agents_n = c.execute("SELECT COUNT(*) FROM agents").fetchone()[0]
            tasks_open = c.execute(
                "SELECT COUNT(*) FROM tasks WHERE status NOT IN ('done','abandoned')"
            ).fetchone()[0]
            tasks_done = c.execute(
                "SELECT COUNT(*) FROM tasks WHERE status='done'"
            ).fetchone()[0]
            audit_n = c.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
            try:
                # Same definition as vitals.compute_vitals: awaiting a Founder
                # decision. (result_json IS NULL would also count
                # approved-but-not-yet-consumed rows.)
                approvals_pending = c.execute(
                    "SELECT COUNT(*) FROM tool_approvals WHERE status='pending'"
                ).fetchone()[0]
            except Exception:
                approvals_pending = 0
            try:
                jobs_pending = c.execute(
                    "SELECT COUNT(*) FROM jobs WHERE status='pending'"
                ).fetchone()[0]
                jobs_done = c.execute(
                    "SELECT COUNT(*) FROM jobs WHERE status='done'"
                ).fetchone()[0]
            except Exception:
                jobs_pending = 0
                jobs_done = 0
        lines = [
            "# HELP ai_organism_agents_total Number of agents on roster.",
            "# TYPE ai_organism_agents_total gauge",
            f"ai_organism_agents_total {agents_n}",
            "# HELP ai_organism_tasks_open Tasks not yet done or abandoned.",
            "# TYPE ai_organism_tasks_open gauge",
            f"ai_organism_tasks_open {tasks_open}",
            "# HELP ai_organism_tasks_done_total Tasks that have been closed as done.",
            "# TYPE ai_organism_tasks_done_total counter",
            f"ai_organism_tasks_done_total {tasks_done}",
            "# HELP ai_organism_audit_log_total Total audit log rows.",
            "# TYPE ai_organism_audit_log_total counter",
            f"ai_organism_audit_log_total {audit_n}",
            "# HELP ai_organism_approvals_pending Pending HITL approvals.",
            "# TYPE ai_organism_approvals_pending gauge",
            f"ai_organism_approvals_pending {approvals_pending}",
            "# HELP ai_organism_jobs_pending Pending background jobs.",
            "# TYPE ai_organism_jobs_pending gauge",
            f"ai_organism_jobs_pending {jobs_pending}",
            "# HELP ai_organism_jobs_done_total Background jobs completed.",
            "# TYPE ai_organism_jobs_done_total counter",
            f"ai_organism_jobs_done_total {jobs_done}",
        ]
        # Vital signs as gauges — lets external monitoring alert on a flatlining
        # or feverish organism the same way it would on host CPU/memory.
        try:
            from ..config import CompanyConfig
            from ..vitals import compute_vitals
            cfg = CompanyConfig.load(paths.company_yaml)
            v = compute_vitals(
                paths.db_path, token_budget=int(cfg.tokens_per_day_global or 0),
                paused=ctrl.is_paused(), shutdown=ctrl.is_shutdown_requested(),
            )
            lines += [
                "# HELP ai_organism_vitality Composite organism health (0-100).",
                "# TYPE ai_organism_vitality gauge",
                f"ai_organism_vitality {v.vitality}",
                "# HELP ai_organism_pulse_bpm Turns per minute (recent window).",
                "# TYPE ai_organism_pulse_bpm gauge",
                f"ai_organism_pulse_bpm {v.pulse_bpm:.4f}",
                "# HELP ai_organism_metabolism_tpm Tokens per minute (recent window).",
                "# TYPE ai_organism_metabolism_tpm gauge",
                f"ai_organism_metabolism_tpm {v.metabolism_tpm:.4f}",
                "# HELP ai_organism_stress Load/temperature (0-100).",
                "# TYPE ai_organism_stress gauge",
                f"ai_organism_stress {v.stress}",
                "# HELP ai_organism_generation Deepest genome generation reached.",
                "# TYPE ai_organism_generation gauge",
                f"ai_organism_generation {v.generation}",
            ]
        except Exception:  # pragma: no cover - metrics must never 500
            pass
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")

    return app


def _autoload() -> FastAPI:
    root = os.environ.get("AI_ORGANISM_ROOT") or os.getcwd()
    return build_app(Paths(root=Path(root)))


# Lazy lookup so importing this module doesn't immediately demand a DB.
class _LazyApp:
    def __init__(self) -> None:
        self._app: FastAPI | None = None

    async def __call__(self, scope, receive, send):
        # Must be `async def` so uvicorn's ASGI auto-detection
        # (inspect of __call__ via iscoroutinefunction) selects ASGI3.
        # A plain `def` is misdetected as ASGI2 and invoked with only
        # `scope`, breaking every request.
        if self._app is None:
            self._app = _autoload()
        await self._app(scope, receive, send)


app = _LazyApp()



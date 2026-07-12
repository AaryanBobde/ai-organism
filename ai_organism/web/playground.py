"""Playground: a multi-tenant public demo host.

Visitors create their own AI Organism company from the browser — no CLI
needed — and get the full Founder dashboard for it: chat, directives, work
board, evolution, the lot. New companies start with no AI provider
configured; the dashboard's setup guide (/welcome) walks each founder
through connecting one (a free Google AI Studio key is the suggested
first step).

Tenancy model (deliberately simple):
  * Each company lives in `<root>/tenants/<tid>/` — a normal AI Organism
    root, so every existing CLI command also works against it.
  * `<tid>` ends in random hex: the tenant URL (`/join/<tid>`) is an
    unguessable capability. Whoever has it can open (and share) the
    company — right for a throwaway demo, not for a company holding
    real secrets.
  * Accounts (email + password, see accounts.py) upgrade that: a company
    with an `owner` in its metadata opens ONLY for a browser signed in
    as that owner — the dispatcher enforces it on every request. Keeping
    a company requires an account and locks it to that account; signing
    in from any browser lists your companies again.
  * The browser carries three cookies: `ai_org_tenant` (the company
    you're currently driving), `ai_org_tenants` (companies you've made or
    joined, for the landing-page list) and `ai_org_session` (your
    signed-in account, HttpOnly).
  * All other paths are forwarded UNCHANGED to the current tenant's
    regular dashboard app, so the dashboard's absolute URLs, htmx polling
    and the SSE stream all work without modification.

Guardrails per tenant: a small daily token budget written into
company.yaml, web tools disabled by default, a global tenant cap, and a
TTL sweep that shuts down and deletes expired companies.

Do NOT set AI_ORGANISM_DASHBOARD_TOKEN on a playground deployment — the
capability URL is the access model here; a token would gate every visitor.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

logger = logging.getLogger(__name__)

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from ..storage.paths import Paths
from .accounts import AccountError, AccountStore

_TEMPLATE_DIR = Path(__file__).parent / "templates"
_META_FILE = "playground.json"
_COOKIE_CURRENT = "ai_org_tenant"
_COOKIE_LIST = "ai_org_tenants"
_COOKIE_SESSION = "ai_org_session"
_COOKIE_SPECTATOR = "ai_org_spectator"
_COOKIE_AGE = 30 * 24 * 3600
_SHOWCASE_TID = "showcase"
_SHOWCASE_REFRESH_S = 3600.0  # rebuild the tour's history when this stale
# How often an in-use company records activity. The TTL sweep measures
# idleness from this (falling back to creation), so an actively-driven
# company isn't dissolved out from under its founder — but we only write
# once per window so ordinary polling doesn't hammer the metadata file.
_TOUCH_THROTTLE_S = 300.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return (s or "company")[:24]


class PlaygroundError(ValueError):
    """User-facing refusal (capacity, bad name) rendered on the landing page."""


class _RateLimiter:
    """Sliding-window per-key limiter; in-memory, which is exactly right for
    a single-process playground (a restart forgiving everyone is fine)."""

    def __init__(self, limit: int, window_s: float) -> None:
        self.limit = int(limit)
        self.window_s = float(window_s)
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        import time
        now = time.monotonic()
        with self._lock:
            hits = [t for t in self._hits.get(key, []) if now - t < self.window_s]
            if len(hits) >= self.limit:
                self._hits[key] = hits
                return False
            hits.append(now)
            self._hits[key] = hits
            if len(self._hits) > 4096:  # drop stale keys, keep memory bounded
                self._hits = {k: v for k, v in self._hits.items()
                              if v and now - v[-1] < self.window_s}
            return True


def _client_ip(request: Request) -> str:
    """Caddy fronts the playground and sets X-Forwarded-For; fall back to
    the socket peer when exposed directly. Best-effort — this feeds a
    politeness throttle, not a security boundary."""
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    client = request.client
    return client.host if client else "unknown"


class Playground:
    """Tenant lifecycle + a cache of built dashboard apps."""

    def __init__(
        self,
        root: Path,
        *,
        max_tenants: int = 25,
        ttl_hours: float = 24.0,
        backend: str = "",
        token_budget: int = 25_000,
    ) -> None:
        self.root = Path(root)
        self.tenants_dir = self.root / "tenants"
        self.tenants_dir.mkdir(parents=True, exist_ok=True)
        self.max_tenants = int(max_tenants)
        self.ttl_hours = float(ttl_hours)
        self.backend = backend
        self.token_budget = int(token_budget)
        self.accounts = AccountStore(self.root / "accounts.sqlite")
        self._apps: dict[str, object] = {}
        self._lock = threading.Lock()

    # ---- inventory -------------------------------------------------------

    def tenant_dir(self, tid: str) -> Path:
        return self.tenants_dir / tid

    def exists(self, tid: str) -> bool:
        if not re.fullmatch(r"[a-z0-9-]{1,64}", tid or ""):
            return False
        d = self.tenant_dir(tid)
        return (d / _META_FILE).is_file() and Paths(root=d).db_path.is_file()

    def meta(self, tid: str) -> dict:
        try:
            return json.loads(
                (self.tenant_dir(tid) / _META_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _write_meta(self, tid: str, meta: dict) -> None:
        """Persist tenant metadata atomically.

        `claim`, `watch_token`, `touch` and the showcase refresh all do a
        read-modify-write of the same file; a torn or interleaved write could
        drop an `owner` (locking someone out) or a `claimed` flag (dissolving a
        kept company). Write to a unique temp file and `os.replace` it into
        place so a reader always sees one whole version.
        """
        d = self.tenant_dir(tid)
        tmp = d / f".{_META_FILE}.{secrets.token_hex(4)}.tmp"
        tmp.write_text(json.dumps(meta), encoding="utf-8")
        os.replace(tmp, d / _META_FILE)

    def touch(self, tid: str, meta: dict | None = None) -> None:
        """Mark a company as recently active so the TTL sweep ages it from
        last use rather than creation. Throttled to one write per window and a
        no-op for claimed/showcase companies (which are never swept)."""
        m = meta if meta is not None else self.meta(tid)
        if not m or m.get("claimed") or m.get("showcase"):
            return
        prev = m.get("last_active") or m.get("created") or ""
        try:
            if prev and (_now() - datetime.fromisoformat(prev)
                         ).total_seconds() < _TOUCH_THROTTLE_S:
                return
        except (ValueError, TypeError):
            pass
        m["last_active"] = _now().isoformat(timespec="seconds")
        try:
            self._write_meta(tid, m)
        except OSError:
            logger.debug("touch: could not update %s activity", tid)

    def list_tenants(self) -> list[dict]:
        out = []
        if not self.tenants_dir.is_dir():
            return out
        for d in sorted(self.tenants_dir.iterdir()):
            if d.is_dir() and (d / _META_FILE).is_file():
                m = self.meta(d.name)
                out.append({"tid": d.name, "name": m.get("name", d.name),
                            "created": m.get("created", ""),
                            "last_active": m.get("last_active", ""),
                            "claimed": bool(m.get("claimed", False)),
                            "owner": str(m.get("owner") or ""),
                            "showcase": bool(m.get("showcase", False))})
        return out

    def owner_of(self, tid: str) -> str:
        """Email of the account this company is locked to; "" when unowned."""
        return str(self.meta(tid).get("owner") or "")

    def watch_token(self, tid: str) -> str:
        """The company's spectator token (minted on first ask).

        `/watch/<tid>/<token>` grants read-only viewing — vitals, work,
        evolution — with every mutating route blocked. Founders share it
        to show their company off without handing over the controls."""
        if not self.exists(tid):
            return ""
        m = self.meta(tid)
        tok = str(m.get("watch") or "")
        if not tok:
            tok = secrets.token_hex(12)
            m["watch"] = tok
            self._write_meta(tid, m)
        return tok

    def claim_tenant(self, tid: str, *, claimed: bool = True,
                     owner: str | None = None) -> bool:
        """Mark a company as kept: the TTL sweep will never dissolve it.

        Kept companies accumulate real secrets (API keys, GitHub tokens),
        so the web layer requires a signed-in account to keep one and
        passes its email as `owner` — from then on the dispatcher opens
        the company only for that account. Returns False when the tenant
        doesn't exist.
        """
        if not self.exists(tid):
            return False
        m = self.meta(tid)
        m["claimed"] = claimed
        m["claimed_ts"] = _now().isoformat(timespec="seconds") if claimed else ""
        if owner is not None:
            m["owner"] = owner
        self._write_meta(tid, m)
        return True

    # ---- lifecycle -------------------------------------------------------

    def create_tenant(self, name: str, mission: str = "", *,
                      owner: str = "") -> str:
        name = (name or "").strip()[:60]
        if not name:
            raise PlaygroundError("Give your company a name.")
        # The showcase tour never eats a visitor slot.
        if len([t for t in self.list_tenants() if not t["showcase"]]) \
                >= self.max_tenants:
            raise PlaygroundError(
                "The playground is at capacity right now — try again later "
                "(idle companies expire automatically).")
        tid = f"{_slug(name)}-{secrets.token_hex(6)}"
        p = Paths(root=self.tenant_dir(tid))
        p.ensure()

        from ..bootstrap import seed_default_org, write_defaults
        from ..config import load_role_templates
        from ..db import init_db
        from ..llm.settings import save_llm_settings
        from ..org import OrgRegistry

        write_defaults(p.roles_dir, p.company_yaml, p.prompts_dir)
        self._patch_company_yaml(p.company_yaml, name=name, mission=mission.strip())
        init_db(p.db_path)
        seed_default_org(p, OrgRegistry(p.db_path), load_role_templates(p.roles_dir))
        # An operator-chosen backend (e.g. a shared local server) is applied
        # to every new tenant; by default tenants start unconfigured and the
        # dashboard's setup guide walks the founder through connecting one.
        if self.backend:
            save_llm_settings(p.db_path, provider=self.backend,
                              updated_by="playground")
        meta: dict = {"name": name,
                      "created": _now().isoformat(timespec="seconds")}
        if owner:
            # Signed-in founders get ownership and permanence from birth —
            # the whole point of the account is that their configuration
            # (keys, tiers, habitat) survives and stays theirs alone.
            meta["owner"] = owner
            meta["claimed"] = True
            meta["claimed_ts"] = meta["created"]
        self._write_meta(tid, meta)
        return tid

    def _patch_company_yaml(self, company_yaml: Path, *, name: str, mission: str) -> None:
        """Tenant guardrails, applied to the default config.

        Comments in the default yaml are lost to the round-trip — fine for
        throwaway playground tenants.
        """
        import yaml
        data = yaml.safe_load(company_yaml.read_text(encoding="utf-8")) or {}
        data["name"] = name
        if mission:
            data["mission"] = mission
        data["tokens_per_day_global"] = self.token_budget
        # Public host: visitors' agents shouldn't fetch the web from the
        # operator's IP. Operators can hand-edit a tenant's yaml to re-enable.
        data["web_tools_enabled"] = False
        # The visitor is their own Founder, so the HITL approval gate is no
        # boundary here — without this, a tenant could approve their agents'
        # shell commands and run code on the host (and read other tenants'
        # data). Never re-enable on a shared deployment.
        data["shell_tools_enabled"] = False
        company_yaml.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
            encoding="utf-8")

    # ---- the showcase tour -----------------------------------------------

    def ensure_showcase(self) -> str:
        """Create (once) the read-only tour company.

        A fresh playground unsells itself: every chart starts blank. The
        tour is a believable, already-lived organism (via demo.build_demo —
        real stores, real lineage, rising fitness) that visitors can browse
        without signup. The dispatcher makes it read-only for everyone;
        it is never swept and never counts against capacity.
        """
        tid = _SHOWCASE_TID
        if self.exists(tid):
            return tid
        from ..control import ControlState
        from ..demo import build_demo
        p = Paths(root=self.tenant_dir(tid))
        build_demo(p, generations=5, reset=True)
        self._patch_company_yaml(
            p.company_yaml, name="Sundial Labs",
            mission="Ship a Chrome extension that summarizes PDFs — and "
                    "get better at shipping with every generation.")
        # The demo's fabricated day burns ~70k tokens; the visitor budget
        # would render as a maxed-out red bar on the tour's Overview.
        import yaml
        data = yaml.safe_load(p.company_yaml.read_text(encoding="utf-8")) or {}
        data["tokens_per_day_global"] = 150_000
        p.company_yaml.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
            encoding="utf-8")
        # The tour must never bounce a spectator into the setup guide.
        ControlState(p.db_path).set("onboarding", "done")
        (p.root / _META_FILE).write_text(json.dumps({
            "name": "Sundial Labs · guided tour",
            "created": _now().isoformat(timespec="seconds"),
            "claimed": True, "showcase": True,
        }), encoding="utf-8")
        return tid

    def _refresh_showcase(self) -> None:
        """Re-live the tour's last 45 minutes when its history goes stale,
        so it never reads as a dormant organism with an old heartbeat."""
        if not self.exists(_SHOWCASE_TID):
            return
        m = self.meta(_SHOWCASE_TID)
        stamp = m.get("refreshed") or m.get("created") or ""
        try:
            age = (_now() - datetime.fromisoformat(stamp)).total_seconds()
        except (ValueError, TypeError):  # bad/naive timestamp → rebuild
            age = _SHOWCASE_REFRESH_S + 1
        if age < _SHOWCASE_REFRESH_S:
            return
        try:
            from ..demo import build_demo
            build_demo(Paths(root=self.tenant_dir(_SHOWCASE_TID)),
                       generations=5, reset=True)
            m["refreshed"] = _now().isoformat(timespec="seconds")
            self._write_meta(_SHOWCASE_TID, m)
        except Exception:  # noqa: BLE001 — a broken tour must not break the landing page
            logger.exception("showcase refresh failed")

    def get_app(self, tid: str):
        with self._lock:
            app = self._apps.get(tid)
            if app is None:
                from .app import build_app
                app = build_app(Paths(root=self.tenant_dir(tid)))
                self._apps[tid] = app
            return app

    # ---- expiry ----------------------------------------------------------

    def sweep(self) -> list[str]:
        """Remove expired tenants; ask running workers to stop first.

        A tenant whose worker is still alive is only *asked* to shut down
        this pass (ControlState flag) and reaped on a later sweep — never
        yank the database out from under a live process. Claimed ("kept")
        companies are never swept.
        """
        self._refresh_showcase()
        removed: list[str] = []
        cutoff = _now() - timedelta(hours=self.ttl_hours)
        for t in self.list_tenants():
            if t.get("claimed"):
                continue
            # Age from last activity, not creation, so a company someone is
            # actively driving isn't dissolved mid-session; fall back to the
            # creation stamp for companies that predate activity tracking.
            ref = t.get("last_active") or t.get("created") or ""
            try:
                ref_dt = datetime.fromisoformat(ref)
            except ValueError:
                continue
            if ref_dt.tzinfo is None:
                ref_dt = ref_dt.replace(tzinfo=timezone.utc)
            if ref_dt > cutoff:
                continue
            tid = t["tid"]
            if self._worker_alive(tid):
                self._request_shutdown(tid)
                continue
            with self._lock:
                self._apps.pop(tid, None)
            try:
                shutil.rmtree(self.tenant_dir(tid))
                removed.append(tid)
            except OSError:
                # On Windows an sqlite connection caught in a garbage cycle
                # (exception tracebacks hold frames) keeps the tenant DB
                # locked until the generational GC runs. Collect and retry
                # once; a genuinely-held handle still lands in the else and
                # the next sweep gets it.
                import gc
                gc.collect()
                try:
                    shutil.rmtree(self.tenant_dir(tid))
                    removed.append(tid)
                except OSError as e:
                    logger.debug("sweep: could not remove %s yet: %s", tid, e)
        return removed

    def _worker_alive(self, tid: str) -> bool:
        try:
            from ..agent.recovery import _pid_alive
            from ..control import ControlState
            ctrl = ControlState(Paths(root=self.tenant_dir(tid)).db_path)
            pid_s = ctrl.get("worker_pid")
            return bool(pid_s) and _pid_alive(int(pid_s))
        except Exception:  # noqa: BLE001 — a broken tenant must not block the sweep
            return False

    def _request_shutdown(self, tid: str) -> None:
        try:
            from ..control import ControlState
            ControlState(Paths(root=self.tenant_dir(tid)).db_path).request_shutdown()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# Web layer
# ---------------------------------------------------------------------------


def _cookie_list(request: Request) -> list[str]:
    raw = request.cookies.get(_COOKIE_LIST, "")
    return [t for t in raw.split("|") if t]


def _set_tenant_cookies(resp, tid: str, known: list[str]):
    if tid not in known:
        known = known + [tid]
    resp.set_cookie(_COOKIE_CURRENT, tid, max_age=_COOKIE_AGE,
                    httponly=True, samesite="lax", path="/")
    resp.set_cookie(_COOKIE_LIST, "|".join(known[-20:]), max_age=_COOKIE_AGE,
                    httponly=True, samesite="lax", path="/")
    return resp


def _is_https(request: Request) -> bool:
    return request.url.scheme == "https" or \
        request.headers.get("x-forwarded-proto", "").lower() == "https"


def _set_session_cookie(resp, token: str, request: Request):
    resp.set_cookie(_COOKIE_SESSION, token, max_age=_COOKIE_AGE,
                    httponly=True, samesite="lax", path="/",
                    secure=_is_https(request))
    return resp


def _err_redirect(msg: str) -> RedirectResponse:
    return RedirectResponse(f"/playground?err={quote(msg)}", status_code=303)


def _build_landing_app(pg: Playground) -> FastAPI:
    templates = Jinja2Templates(directory=str(_TEMPLATE_DIR))
    app = FastAPI(title="AI Organism Playground")
    # Same cross-origin write protection as the tenant dashboards: without it
    # any web page could sign visitors up / found companies / flip claims via
    # form POSTs (SameSite=Lax only protects the endpoints that read cookies).
    from .app import install_same_origin_guard
    install_same_origin_guard(app)
    # Per-IP politeness throttles: without them one script could found
    # companies until the capacity cap locks every real visitor out.
    create_limit = _RateLimiter(3, 3600.0)
    signup_limit = _RateLimiter(5, 3600.0)
    # Per-IP sign-in throttle. The AccountStore already locks out a single
    # email after repeated failures, but that doesn't slow an attacker
    # spraying one guess across many emails from one host; this does. The
    # window is generous enough for a human fat-fingering their password.
    login_limit = _RateLimiter(10, 300.0)

    def _session_email(request: Request) -> str:
        return pg.accounts.session_email(
            request.cookies.get(_COOKIE_SESSION, ""))

    @app.get("/playground", response_class=HTMLResponse)
    def landing(request: Request, err: str = ""):
        pg.sweep()
        known = _cookie_list(request)
        email = _session_email(request)
        tenants = [t for t in pg.list_tenants() if not t["showcase"]]
        # Yours = owned by your account (from any browser), plus unowned
        # companies this browser opened. Never someone else's.
        mine = [t for t in tenants
                if (t["owner"] and t["owner"] == email)
                or (not t["owner"] and t["tid"] in known)]
        for t in mine:
            t["watch"] = pg.watch_token(t["tid"])
        return templates.TemplateResponse(request, "playground.html", {
            "request": request,
            "mine": mine,
            "current": request.cookies.get(_COOKIE_CURRENT, ""),
            "user_email": email,
            "has_showcase": pg.exists(_SHOWCASE_TID),
            "active": len(tenants),
            "claimed": sum(1 for t in tenants if t["claimed"]),
            "capacity": pg.max_tenants,
            "ttl_hours": int(pg.ttl_hours),
            "backend": pg.backend,
            "budget": pg.token_budget,
            "err": err,
        })

    @app.post("/playground/signup")
    def signup(request: Request, email: str = Form(...),
               password: str = Form(...)):
        if not signup_limit.allow(_client_ip(request)):
            return _err_redirect(
                "Lots of new accounts from your network just now — "
                "try again in a little while.")
        try:
            email_n = pg.accounts.create_user(email, password)
        except AccountError as e:
            return _err_redirect(str(e))
        token = pg.accounts.create_session(email_n)
        return _set_session_cookie(
            RedirectResponse("/playground", status_code=303), token, request)

    @app.post("/playground/login")
    def login(request: Request, email: str = Form(...),
              password: str = Form(...)):
        if not login_limit.allow(_client_ip(request)):
            return _err_redirect(
                "Too many sign-in attempts from your network just now — "
                "wait a minute and try again.")
        try:
            email_n = pg.accounts.authenticate(email, password)
        except AccountError as e:
            return _err_redirect(str(e))
        if not email_n:
            return _err_redirect("Wrong email or password.")
        token = pg.accounts.create_session(email_n)
        return _set_session_cookie(
            RedirectResponse("/playground", status_code=303), token, request)

    @app.post("/playground/logout")
    def logout(request: Request):
        pg.accounts.end_session(request.cookies.get(_COOKIE_SESSION, ""))
        resp = RedirectResponse("/playground", status_code=303)
        resp.delete_cookie(_COOKIE_SESSION, path="/")
        return resp

    @app.post("/playground/claim")
    def claim(request: Request, tid: str = Form(...), keep: str = Form("1")):
        """Keep (or release) a company — exempts it from the TTL sweep.

        Keeping requires a signed-in account and locks the company to it:
        kept companies hold real secrets (API keys, GitHub tokens), so a
        shareable capability link is not a strong enough key to one.
        """
        email = _session_email(request)
        if not email:
            return _err_redirect(
                "Sign in (or create an account) to keep a company.")
        if pg.meta(tid).get("showcase"):
            return _err_redirect(
                "The tour company belongs to everyone — found your own "
                "to keep.")
        owner = pg.owner_of(tid)
        if owner and owner != email:
            return _err_redirect("That company belongs to another account.")
        if not owner and tid not in _cookie_list(request):
            return _err_redirect("Open a company before keeping it.")
        if not pg.claim_tenant(tid, claimed=(keep == "1"), owner=email):
            return _err_redirect("That company no longer exists.")
        return _set_tenant_cookies(
            RedirectResponse("/playground", status_code=303),
            tid, _cookie_list(request))

    @app.post("/playground/create")
    def create(request: Request, name: str = Form(...), mission: str = Form("")):
        if not create_limit.allow(_client_ip(request)):
            return _err_redirect(
                "You're founding companies quickly — give the last one a "
                "moment to live, and try again in a while.")
        pg.sweep()
        try:
            tid = pg.create_tenant(name, mission,
                                   owner=_session_email(request))
        except PlaygroundError as e:
            return _err_redirect(str(e))
        return _set_tenant_cookies(
            RedirectResponse("/", status_code=303), tid, _cookie_list(request))

    @app.get("/playground/tour")
    def tour():
        """Enter the showcase company as a spectator — no signup."""
        if not pg.exists(_SHOWCASE_TID):
            return _err_redirect("The tour isn't available on this host.")
        resp = RedirectResponse("/", status_code=303)
        # Current-tenant cookie only: never in the visitor's tenant list,
        # so it can't show up as "yours" — and the dispatcher makes the
        # showcase read-only for everyone regardless of cookies.
        resp.set_cookie(_COOKIE_CURRENT, _SHOWCASE_TID, max_age=_COOKIE_AGE,
                        httponly=True, samesite="lax", path="/")
        return resp

    @app.get("/watch/{tid}/{token}")
    def watch(request: Request, tid: str, token: str):
        """Spectator entrance: read-only, no account needed."""
        good = pg.exists(tid) and token \
            and secrets.compare_digest(token, pg.meta(tid).get("watch") or "")
        if not good:
            return _err_redirect(
                "That watch link doesn't work — the company may be gone.")
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(_COOKIE_CURRENT, tid, max_age=_COOKIE_AGE,
                        httponly=True, samesite="lax", path="/")
        resp.set_cookie(_COOKIE_SPECTATOR, f"{tid}:{token}",
                        max_age=_COOKIE_AGE, httponly=True, samesite="lax",
                        path="/")
        return resp

    @app.get("/join/{tid}")
    def join(request: Request, tid: str):
        if not pg.exists(tid):
            return _err_redirect("That company no longer exists.")
        if pg.meta(tid).get("showcase"):
            return RedirectResponse("/playground/tour", status_code=303)
        owner = pg.owner_of(tid)
        if owner and owner != _session_email(request):
            return _err_redirect(
                "That company is locked to an account — sign in as its "
                "owner to open it.")
        return _set_tenant_cookies(
            RedirectResponse("/", status_code=303), tid, _cookie_list(request))

    @app.get("/playground/healthz")
    def healthz():
        return {"ok": True, "tenants": len(pg.list_tenants())}

    return app


_SPECTATOR_BLOCKED_HTML = """<!doctype html><html><head><title>Read-only</title>
<style>body{background:#0a0e0a;color:#a4b19c;font-family:system-ui,sans-serif;
display:grid;place-items:center;min-height:100vh;margin:0}
div{max-width:420px;text-align:center;padding:2rem}
b{color:#e5b95e}</style></head><body><div>
<p style="font-size:2rem">👀</p>
<p>You're watching this company as a <b>spectator</b> — the view is
read-only. Ask the founder for the join link to take the controls, or
<a href="/playground" style="color:#e5b95e">found your own company</a>.</p>
</div></body></html>"""


class PlaygroundDispatcher:
    """Top-level ASGI app: `/playground*`, `/join/*` and `/watch/*` go to
    the landing app; everything else is forwarded verbatim to the current
    tenant's dashboard (selected by cookie), so the dashboard's absolute
    URLs, htmx partials and SSE stream need no rewriting.

    Access decided per request (cookies are client-supplied):
      * owned tenant   → full access only for a session signed in as owner;
      * unowned tenant → full access only with the join capability (tid in
        the browser's tenant list — set by /join and /create, never /watch);
      * spectator      → anyone with the /watch cookie: GET/HEAD only, and
        the Settings page is off-limits;
      * otherwise      → bounced to the landing page.
    """

    def __init__(self, pg: Playground) -> None:
        self.pg = pg
        self.landing = _build_landing_app(pg)

    def _spectator_ok(self, request: Request, tid: str) -> bool:
        raw = request.cookies.get(_COOKIE_SPECTATOR, "")
        c_tid, _, c_tok = raw.partition(":")
        if c_tid != tid or not c_tok:
            return False
        return secrets.compare_digest(
            c_tok, self.pg.meta(tid).get("watch") or "")

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            await self.landing(scope, receive, send)
            return
        path = scope.get("path", "/")
        if path == "/playground" or path.startswith("/playground/") \
                or path.startswith("/join/") or path.startswith("/watch/"):
            await self.landing(scope, receive, send)
            return
        request = Request(scope)
        tid = request.cookies.get(_COOKIE_CURRENT, "")
        if tid and self.pg.exists(tid):
            meta = self.pg.meta(tid)
            if meta.get("showcase"):
                # The tour is read-only for everyone, cookies be damned.
                method = scope.get("method", "GET").upper()
                if method in ("GET", "HEAD") and not (
                        path.startswith("/settings")
                        or path.startswith("/welcome")):
                    await self.pg.get_app(tid)(scope, receive, send)
                else:
                    await HTMLResponse(_SPECTATOR_BLOCKED_HTML,
                                       status_code=403)(scope, receive, send)
                return
            owner = self.pg.owner_of(tid)
            if owner:
                full = owner == self.pg.accounts.session_email(
                    request.cookies.get(_COOKIE_SESSION, ""))
            else:
                full = tid in _cookie_list(request)
            if full:
                # Real interaction by the owner/holder counts as activity, so
                # the TTL sweep ages an in-use company from now, not birth.
                self.pg.touch(tid, meta)
                await self.pg.get_app(tid)(scope, receive, send)
                return
            if self._spectator_ok(request, tid):
                method = scope.get("method", "GET").upper()
                if method in ("GET", "HEAD") and not (
                        path.startswith("/settings")
                        or path.startswith("/welcome")):
                    await self.pg.get_app(tid)(scope, receive, send)
                    return
                resp = HTMLResponse(_SPECTATOR_BLOCKED_HTML, status_code=403)
                await resp(scope, receive, send)
                return
            if owner:
                resp = _err_redirect(
                    "That company is locked to an account — sign in as its "
                    "owner to open it.")
            else:
                resp = _err_redirect(
                    "Open that company with its /join link.")
            resp.delete_cookie(_COOKIE_CURRENT, path="/")
            await resp(scope, receive, send)
            return
        resp = RedirectResponse("/playground", status_code=307)
        await resp(scope, receive, send)


def build_playground(
    root: Path,
    *,
    max_tenants: int = 25,
    ttl_hours: float = 24.0,
    backend: str = "",
    token_budget: int = 25_000,
    showcase: bool = False,
) -> PlaygroundDispatcher:
    pg = Playground(
        root, max_tenants=max_tenants, ttl_hours=ttl_hours,
        backend=backend, token_budget=token_budget)
    if showcase:
        pg.ensure_showcase()
    return PlaygroundDispatcher(pg)

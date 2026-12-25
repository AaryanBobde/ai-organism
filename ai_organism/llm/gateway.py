"""Rate-limited single-flight LLM gateway.

The whole company funnels through one of these. A single asyncio.Lock guarantees
exactly one in-flight call at a time *within the process* — that's how we honor
the "one API key" constraint.

By default a cross-process advisory lock is also held for the duration of each
call when a sqlite path is provided, so concurrent processes
(e.g. running `ai-organism run` twice) won't collide on the API. Set
`AI_ORGANISM_GATEWAY_LOCK=0` to opt out.

The gateway also enforces:
  * a global per-day token budget (CompanyConfig.tokens_per_day_global),
  * a backend circuit breaker (CompanyConfig.max_consecutive_failures).
Both are off by default (value 0) to preserve legacy behavior.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Protocol

logger = logging.getLogger(__name__)


class BackendTrippedError(RuntimeError):
    """Raised when the circuit breaker has tripped."""


class BudgetExceededError(RuntimeError):
    """Raised when the global daily token budget is exhausted."""


@dataclass
class LLMRequest:
    system: str
    messages: list[dict[str, str]]
    max_tokens: int = 1024
    temperature: float = 0.7
    stop: list[str] | None = None
    # Optional native function-calling. Backends that don't support tools
    # should ignore these. The runtime continues to
    # use the regex tool_call DSL when tool_calls is empty in the response.
    tools: list[dict] | None = None
    tool_choice: str | None = None  # "auto" | "none" | a tool name
    # Model tier requested for this call (see ai_organism.llm.tiers). Empty —
    # or a tier the gateway doesn't know — routes to the default backend.
    tier: str = ""


@dataclass
class LLMResponse:
    text: str
    prompt_tokens: int = 0
    output_tokens: int = 0
    duration_ms: int = 0
    backend: str = "unknown"
    raw: dict = field(default_factory=dict)
    # List of {"name": str, "arguments": dict} produced by the model when
    # native function-calling is supported.
    tool_calls: list[dict] = field(default_factory=list)
    # Tier that actually served the call ("" = the default backend).
    tier: str = ""
    # The model stopped at its length limit, so the text is probably incomplete.
    truncated: bool = False


class LLMBackend(Protocol):
    name: str
    async def complete(self, req: LLMRequest) -> LLMResponse: ...


NO_PROVIDER_MSG = (
    "No AI provider is configured. Open the dashboard's setup guide (/welcome) "
    "or Settings and connect a provider — Google AI Studio offers a free "
    "Gemini API key, and any other supported provider works too."
)


class UnconfiguredBackend:
    """Stands in when no provider has been chosen yet.

    Every call fails with the same actionable message the dashboard shows, so
    a worker started against an unconfigured company says exactly what to do
    instead of dumping a transport error.
    """

    name = "unconfigured"

    async def complete(self, req: LLMRequest) -> LLMResponse:
        raise RuntimeError(NO_PROVIDER_MSG)


# Extension point: map a Provider.kind to a backend factory taking the
# ResolvedBackend. Lets embedders (and the test suite, which registers an
# offline deterministic backend) plug in kinds the product doesn't ship.
_KIND_FACTORIES: dict[str, Callable] = {}


def register_backend_kind(kind: str, factory: Callable) -> None:
    _KIND_FACTORIES[kind] = factory


class LLMGateway:
    """Serializes every LLM call across the entire process (and optionally process-group)."""

    def __init__(
        self,
        backend: LLMBackend,
        min_interval_s: float = 0.0,
        *,
        db_path: Path | None = None,
        tokens_per_day_global: int = 0,
        max_consecutive_failures: int = 0,
        circuit_breaker_cooldown_seconds: float = 60.0,
        lock_stale_seconds: float = 300.0,
        backend_factory: Callable[[], "LLMBackend"] | None = None,
        tier_factories: dict[str, Callable[[], "LLMBackend"]] | None = None,
    ):
        self._backend = backend
        # When provided, the gateway watches llm_settings.updated_ts and rebuilds
        # the backend on change, so a running `ai-organism run` picks up provider
        # changes made in the dashboard without a restart. None = static backend.
        self._backend_factory = backend_factory
        self._settings_mtime: str | None = None
        # Model tiers: named lazy backends (see ai_organism.llm.tiers). A tier
        # backend is built on first use; a build failure logs once and falls
        # back to the default backend so a mis-keyed tier can't halt the org.
        self._tier_factories = dict(tier_factories or {})
        self._tier_backends: dict[str, LLMBackend] = {}
        self._tier_failed: set[str] = set()
        self._lock = asyncio.Lock()
        # A cross-process lock held longer than this (with no live holder) is
        # presumed orphaned and may be stolen. Matches the startup sweep window.
        self._lock_stale_seconds = max(1.0, float(lock_stale_seconds))
        self._min_interval = min_interval_s
        self._last_call_ts = 0.0
        self._db_path = db_path
        # Default ON when a db_path is supplied. Explicit "0" disables.
        env = os.environ.get("AI_ORGANISM_GATEWAY_LOCK")
        self._cross_process = (env != "0") if db_path is not None else (env == "1")
        self._holder = f"pid={os.getpid()}"
        self._tokens_per_day_global = max(0, int(tokens_per_day_global))
        self._max_consec_failures = max(0, int(max_consecutive_failures))
        self._cooldown_s = max(0.0, float(circuit_breaker_cooldown_seconds))
        self._consec_failures = 0
        self._tripped_until: float = 0.0  # epoch seconds; 0 = not tripped

    @property
    def backend_name(self) -> str:
        return self._backend.name

    @property
    def consecutive_failures(self) -> int:
        return self._consec_failures

    @property
    def is_tripped(self) -> bool:
        return self._tripped_until > time.time()

    def _today(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _check_budget(self) -> None:
        if self._tokens_per_day_global <= 0 or not self._db_path:
            return
        from ..db import connect
        today = self._today()
        with connect(self._db_path) as c:
            row = c.execute(
                "SELECT COALESCE(SUM(prompt_tokens+output_tokens), 0) AS n "
                "FROM turns WHERE substr(ts,1,10)=?",
                (today,),
            ).fetchone()
        spent = int(row["n"] or 0) if row else 0
        if spent >= self._tokens_per_day_global:
            self._audit("budget.halt",
                        {"tokens_today": spent, "limit": self._tokens_per_day_global})
            logger.warning("global daily token budget exhausted: %d/%d",
                           spent, self._tokens_per_day_global)
            raise BudgetExceededError(
                f"global daily token budget exhausted: {spent}/{self._tokens_per_day_global}"
            )

    def _check_circuit(self) -> None:
        if self._max_consec_failures <= 0:
            return
        if self.is_tripped:
            raise BackendTrippedError(
                f"backend {self._backend.name!r} tripped (consecutive_failures="
                f"{self._consec_failures}); cooling down"
            )

    def _audit(self, event: str, payload: dict) -> None:
        if not self._db_path:
            return
        try:
            from ..db import connect
            from ..util import write_audit
            with connect(self._db_path) as c:
                write_audit(c, event=event, actor_id=None, payload=payload)
        except Exception:
            # Auditing must not mask the original error.
            pass

    def _holder_is_stale(self, holder: str | None, acquired_ts: float | None) -> bool:
        """A held lock is stealable if its holder process is gone or it has
        been held implausibly long (the holder was SIGKILL'd mid-call and
        never released). Without this, a live peer would spin forever on a
        dead holder's lock — the startup sweep only covers fresh processes.
        """
        if not holder:
            return False
        age = (time.time() - float(acquired_ts)) if acquired_ts else 0.0
        if age > self._lock_stale_seconds:
            return True
        if isinstance(holder, str) and holder.startswith("pid="):
            try:
                pid = int(holder[4:])
            except ValueError:
                return False
            from ..agent.recovery import _pid_alive
            return not _pid_alive(pid)
        return False

    async def _acquire_xproc(self) -> None:
        if not (self._cross_process and self._db_path):
            return
        from ..db import connect  # late import; avoids cycles
        # Spin until we successfully claim the row.
        while True:
            with connect(self._db_path) as c:
                c.execute("BEGIN IMMEDIATE")
                row = c.execute(
                    "SELECT holder, acquired_ts FROM gateway_lock WHERE id=1"
                ).fetchone()
                if row is None:
                    c.execute(
                        "INSERT INTO gateway_lock (id, holder, acquired_ts) VALUES (1, ?, ?)",
                        (self._holder, time.time()),
                    )
                    c.execute("COMMIT")
                    return
                if row["holder"] is None or self._holder_is_stale(
                    row["holder"], row["acquired_ts"]
                ):
                    stolen_from = row["holder"]
                    c.execute(
                        "UPDATE gateway_lock SET holder=?, acquired_ts=? WHERE id=1",
                        (self._holder, time.time()),
                    )
                    c.execute("COMMIT")
                    if stolen_from:
                        self._audit("gateway.lock.stolen",
                                    {"prev_holder": stolen_from, "by": self._holder})
                        logger.warning(
                            "stole stale gateway lock from %s (now held by %s)",
                            stolen_from, self._holder,
                        )
                    return
                c.execute("ROLLBACK")
            await asyncio.sleep(0.05)

    async def _release_xproc(self) -> None:
        if not (self._cross_process and self._db_path):
            return
        from ..db import connect
        with connect(self._db_path) as c:
            c.execute("UPDATE gateway_lock SET holder=NULL WHERE id=1 AND holder=?", (self._holder,))

    def _maybe_reload_backend(self) -> None:
        """Rebuild the backend if the saved LLM settings changed.

        Cheap on the hot path: one indexed single-row read. Only active when a
        backend_factory was supplied (i.e. the gateway was built from settings).
        A build failure (e.g. a newly-selected provider with no key) is logged
        and the previous working backend is kept.
        """
        if not (self._backend_factory and self._db_path):
            return
        from ..db import connect
        try:
            with connect(self._db_path) as c:
                row = c.execute(
                    "SELECT updated_ts FROM llm_settings WHERE id=1"
                ).fetchone()
        except Exception:
            return
        ts = row["updated_ts"] if row else ""
        if self._settings_mtime is None:
            # Prime on first call; current backend already reflects these settings.
            self._settings_mtime = ts
            return
        if ts == self._settings_mtime:
            return
        try:
            new_backend = self._backend_factory()
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "LLM settings changed but the new backend failed to build; "
                "keeping %r: %s", self._backend.name, e,
            )
            self._settings_mtime = ts  # don't retry a broken config every call
            return
        prev = self._backend.name
        self._backend = new_backend
        self._settings_mtime = ts
        # Saved settings may carry the API key tier backends resolve against —
        # drop the tier cache so they rebuild lazily with the fresh settings.
        self._tier_backends.clear()
        self._tier_failed.clear()
        logger.warning("LLM backend reloaded: %r -> %r (settings changed)",
                       prev, new_backend.name)
        self._audit("gateway.backend.reloaded",
                    {"from": prev, "to": new_backend.name})

    def _backend_for(self, tier: str) -> tuple["LLMBackend", str]:
        """Resolve the backend serving this call: ``(backend, tier_name)``.

        ``tier_name`` is "" when the default backend serves it (no tier
        requested, unknown tier, or the tier backend failed to build).
        """
        if not tier or tier in self._tier_failed:
            return (self._backend, "")
        cached = self._tier_backends.get(tier)
        if cached is not None:
            return (cached, tier)
        factory = self._tier_factories.get(tier)
        if factory is None:
            return (self._backend, "")
        try:
            built = factory()
        except Exception as e:  # noqa: BLE001
            self._tier_failed.add(tier)
            logger.warning(
                "model tier %r backend failed to build; its calls fall back "
                "to %r: %s", tier, self._backend.name, e)
            self._audit("gateway.tier.fallback",
                        {"tier": tier, "to": self._backend.name, "error": str(e)})
            return (self._backend, "")
        self._tier_backends[tier] = built
        return (built, tier)

    async def complete(self, req: LLMRequest) -> LLMResponse:
        async with self._lock:
            self._maybe_reload_backend()
            self._check_circuit()
            self._check_budget()
            backend, served_tier = self._backend_for(req.tier)
            await self._acquire_xproc()
            try:
                if self._min_interval > 0:
                    elapsed = time.monotonic() - self._last_call_ts
                    if elapsed < self._min_interval:
                        await asyncio.sleep(self._min_interval - elapsed)
                t0 = time.monotonic()
                try:
                    resp = await backend.complete(req)
                except (asyncio.CancelledError, KeyboardInterrupt):
                    # Operator/loop cancellation is not a backend fault — don't
                    # count it toward the circuit breaker or it would trip on Ctrl-C.
                    raise
                except BaseException:
                    self._consec_failures += 1
                    if (
                        self._max_consec_failures > 0
                        and self._consec_failures >= self._max_consec_failures
                    ):
                        # Trip the breaker for the configured cooldown.
                        self._tripped_until = time.time() + self._cooldown_s
                        self._audit(
                            "gateway.tripped",
                            {
                                "backend": backend.name,
                                "consecutive_failures": self._consec_failures,
                                "cooldown_seconds": self._cooldown_s,
                            },
                        )
                        logger.error(
                            "circuit breaker tripped for backend %r after %d "
                            "consecutive failures; cooling down %.0fs",
                            backend.name, self._consec_failures,
                            self._cooldown_s,
                        )
                    raise
                else:
                    self._consec_failures = 0
                    if self._tripped_until:
                        self._tripped_until = 0.0
                resp.duration_ms = int((time.monotonic() - t0) * 1000)
                resp.backend = backend.name
                resp.tier = served_tier
                self._last_call_ts = time.monotonic()
                return resp
            finally:
                await self._release_xproc()


def build_backend_from_resolved(resolved) -> "LLMBackend":
    """Instantiate the right backend class for a resolved provider/model/key."""
    p = resolved.provider
    custom = _KIND_FACTORIES.get(p.kind)
    if custom is not None:
        return custom(resolved)
    if p.kind == "none":
        return UnconfiguredBackend()
    if p.kind == "cli":
        from .cli_backend import build_cli_backend
        return build_cli_backend(p.id, resolved.model)
    if p.kind == "anthropic":
        from .anthropic_backend import AnthropicBackend
        return AnthropicBackend(
            api_key=resolved.api_key or None,
            base_url=resolved.base_url or None,
            model=resolved.model or None,
        )
    if p.kind == "ollama":
        from .local_backend import OllamaBackend
        b = OllamaBackend()
        if resolved.base_url:
            bu = resolved.base_url
            if not bu.startswith(("http://", "https://")):
                bu = "http://" + bu
            b.base_url = bu.rstrip("/")
        if resolved.model:
            b.model = resolved.model
        return b
    # Everything else speaks the OpenAI /chat/completions wire format.
    from .openai_backend import OpenAIBackend
    return OpenAIBackend(
        api_key=resolved.api_key or None,
        base_url=resolved.base_url or None,
        model=resolved.model or None,
        name=p.id,
        requires_key=p.requires_key,
    )


def build_gateway(
    backend_name: str | None = None,
    *,
    db_path: Path | None = None,
    default_backend: str = "",
    tokens_per_day_global: int = 0,
    max_consecutive_failures: int = 0,
    circuit_breaker_cooldown_seconds: float = 60.0,
    tier_specs: list | None = None,
) -> LLMGateway:
    kw = {
        "db_path": db_path,
        "tokens_per_day_global": tokens_per_day_global,
        "max_consecutive_failures": max_consecutive_failures,
        "circuit_breaker_cooldown_seconds": circuit_breaker_cooldown_seconds,
    }
    if tier_specs:
        from .tiers import tier_backend_factories
        kw["tier_factories"] = tier_backend_factories(tier_specs, db_path)

    # No explicit name → resolve from saved dashboard settings, then env, then
    # the config default, and watch for live changes (hot-reload).
    if backend_name is None:
        from .settings import resolve_backend

        def _factory() -> "LLMBackend":
            return build_backend_from_resolved(
                resolve_backend(db_path, default_backend=default_backend)
            )

        return LLMGateway(_factory(), min_interval_s=0.0,
                          backend_factory=_factory, **kw)

    name = backend_name.lower()
    # Legacy explicit names keep reading their own env vars (back-compat).
    if name == "openai":
        from .openai_backend import OpenAIBackend
        return LLMGateway(OpenAIBackend(), min_interval_s=0.0, **kw)
    if name == "copilot":
        from .copilot_backend import CopilotBackend
        return LLMGateway(CopilotBackend(), min_interval_s=0.5, **kw)
    if name == "local":
        from .local_backend import LocalOpenAIBackend
        return LLMGateway(LocalOpenAIBackend(), min_interval_s=0.0, **kw)
    if name == "ollama":
        from .local_backend import OllamaBackend
        return LLMGateway(OllamaBackend(), min_interval_s=0.0, **kw)

    # New hosted providers (anthropic, gemini, deepseek, kimi, glm, qwen)
    # resolved from the registry + their env key.
    from .providers import get_provider
    from .settings import resolve_provider
    if get_provider(name) is not None:
        return LLMGateway(
            build_backend_from_resolved(resolve_provider(name)), **kw
        )
    raise ValueError(f"Unknown backend: {name!r}")

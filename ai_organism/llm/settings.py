"""Persisted LLM provider settings (the dashboard Settings page writes here).

The effective backend is resolved with this precedence:

    DB ``llm_settings`` row  >  ``AI_ORGANISM_BACKEND`` env  >  config default

The API key for the active provider is resolved as:

    DB ``llm_settings.api_key``  >  provider's ``key_env`` environment variable

Settings live in the gitignored ``data/`` SQLite DB — the same trust boundary
as ``data/.dashboard_token`` — never in the committed ``config/company.yaml``.
"""
from __future__ import annotations

import logging
import os
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .providers import UNCONFIGURED, Provider, get_provider

logger = logging.getLogger(__name__)

# When the OS keyring is used, the DB stores this sentinel instead of the secret;
# the real key lives in the platform credential store under this service/user.
_KEYRING_SENTINEL = "__keyring__"
_KEYRING_SERVICE = "ai_organism"
_KEYRING_USER = "llm_api_key"


def _keyring():
    """Return the keyring module if a usable backend is available, else None."""
    try:
        import keyring
        from keyring.backends.fail import Keyring as _FailKeyring
        if isinstance(keyring.get_keyring(), _FailKeyring):
            return None
        return keyring
    except Exception:
        return None


def _secure_file(path: Path) -> None:
    """Best-effort tighten file perms to owner-only (no-op where unsupported)."""
    try:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)  # 0o600
    except OSError:
        pass


@dataclass
class LLMSettings:
    provider: str
    model: str = ""
    base_url: str = ""
    api_key: str = ""
    updated_ts: str = ""
    updated_by: str | None = None
    # Where the resolved key came from: "keyring" | "local" (plaintext DB) | "".
    key_location: str = ""

    @property
    def has_key(self) -> bool:
        return bool(self.api_key)


def load_llm_settings(db_path: Path) -> LLMSettings | None:
    """Return the saved settings row, or None if none has been saved yet.

    A key stored in the OS keyring is transparently resolved, so the rest of the
    code always sees the real key in ``LLMSettings.api_key``.
    """
    from ..db import connect
    try:
        with connect(db_path) as c:
            row = c.execute(
                "SELECT provider, model, base_url, api_key, updated_ts, updated_by "
                "FROM llm_settings WHERE id=1"
            ).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    raw_key = row["api_key"] or ""
    key_location = ""
    api_key = raw_key
    if raw_key == _KEYRING_SENTINEL:
        kr = _keyring()
        api_key = (kr.get_password(_KEYRING_SERVICE, _KEYRING_USER) or "") if kr else ""
        key_location = "keyring"
    elif raw_key:
        key_location = "local"
    return LLMSettings(
        provider=row["provider"],
        model=row["model"] or "",
        base_url=row["base_url"] or "",
        api_key=api_key,
        updated_ts=row["updated_ts"] or "",
        updated_by=row["updated_by"],
        key_location=key_location,
    )


def save_llm_settings(
    db_path: Path,
    *,
    provider: str,
    model: str = "",
    base_url: str = "",
    api_key: str | None = None,
    updated_by: str | None = "founder",
) -> LLMSettings:
    """Upsert the single settings row.

    ``api_key=None`` keeps the previously stored key (so the UI can omit the
    field to leave a saved key untouched). Pass an empty string to clear it.
    """
    from ..db import connect
    from ..util import write_audit

    # Decide what goes in the api_key column (the secret itself, the keyring
    # sentinel, or the empty string), preferring the OS keyring when available.
    if api_key is None:
        # Keep whatever is already stored (sentinel / plaintext / empty) —
        # but only if the provider is unchanged. A key entered for one
        # provider must never be silently sent to another's API, so switching
        # providers without supplying a key clears the stored one.
        try:
            with connect(db_path) as c:
                row = c.execute(
                    "SELECT provider, api_key FROM llm_settings WHERE id=1"
                ).fetchone()
            if row and row["provider"] == provider:
                stored = row["api_key"] or ""
            else:
                stored = ""
                if row and (row["api_key"] or "") == _KEYRING_SENTINEL:
                    kr = _keyring()
                    if kr:  # drop the now-orphaned keyring entry too
                        try:
                            kr.delete_password(_KEYRING_SERVICE, _KEYRING_USER)
                        except Exception:
                            pass
        except Exception:
            stored = ""
    else:
        key = api_key or ""
        kr = _keyring()
        if key and kr:
            try:
                kr.set_password(_KEYRING_SERVICE, _KEYRING_USER, key)
                stored = _KEYRING_SENTINEL
            except Exception as e:  # noqa: BLE001
                logger.warning("OS keyring unavailable; storing key in local DB: %s", e)
                stored = key
        else:
            if not key and kr:  # clearing → also drop any keyring entry
                try:
                    kr.delete_password(_KEYRING_SERVICE, _KEYRING_USER)
                except Exception:
                    pass
            stored = key

    key_location = ("keyring" if stored == _KEYRING_SENTINEL
                    else ("local" if stored else ""))
    ts = datetime.now(timezone.utc).isoformat()
    with connect(db_path) as c:
        c.execute(
            """
            INSERT INTO llm_settings (id, provider, model, base_url, api_key, updated_ts, updated_by)
            VALUES (1, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                provider=excluded.provider, model=excluded.model,
                base_url=excluded.base_url, api_key=excluded.api_key,
                updated_ts=excluded.updated_ts, updated_by=excluded.updated_by
            """,
            (provider, model, base_url, stored, ts, updated_by),
        )
        # Audit the change but never record the secret itself.
        try:
            write_audit(
                c, event="llm.settings.updated", actor_id=updated_by,
                payload={"provider": provider, "model": model,
                         "base_url": base_url, "key_set": bool(stored),
                         "key_location": key_location},
            )
        except Exception:
            pass
    # The plaintext fallback path keeps the key in this DB file; tighten perms.
    _secure_file(db_path)
    return load_llm_settings(db_path)  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Per-provider keys (the Model Tiers form writes here)
#
# ``llm_settings`` stores exactly one key — the active default backend's.
# Tiers can bind other providers to rank bands; each such provider's key
# lives in ``llm_provider_keys``, one row per provider. Keyring-backed when
# available, exactly like the main settings key.
# ---------------------------------------------------------------------------


def _provider_keyring_user(provider: str) -> str:
    return f"{_KEYRING_USER}.{provider}"


def save_provider_key(
    db_path: Path,
    *,
    provider: str,
    api_key: str,
    updated_by: str | None = "founder",
) -> None:
    """Upsert (or clear, with ``api_key=''``) one provider's stored key."""
    from ..db import connect
    from ..util import write_audit

    key = api_key or ""
    kr = _keyring()
    if key and kr:
        try:
            kr.set_password(_KEYRING_SERVICE, _provider_keyring_user(provider), key)
            stored = _KEYRING_SENTINEL
        except Exception as e:  # noqa: BLE001
            logger.warning("OS keyring unavailable; storing key in local DB: %s", e)
            stored = key
    else:
        if not key and kr:
            try:
                kr.delete_password(_KEYRING_SERVICE, _provider_keyring_user(provider))
            except Exception:
                pass
        stored = key

    ts = datetime.now(timezone.utc).isoformat()
    with connect(db_path) as c:
        if stored:
            c.execute(
                """
                INSERT INTO llm_provider_keys (provider, api_key, updated_ts, updated_by)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(provider) DO UPDATE SET
                    api_key=excluded.api_key, updated_ts=excluded.updated_ts,
                    updated_by=excluded.updated_by
                """,
                (provider, stored, ts, updated_by),
            )
        else:
            c.execute("DELETE FROM llm_provider_keys WHERE provider=?", (provider,))
        try:
            write_audit(
                c, event="llm.provider_key.updated", actor_id=updated_by,
                payload={"provider": provider, "key_set": bool(stored)},
            )
        except Exception:
            pass
    _secure_file(db_path)


def load_provider_key(db_path: Path, provider: str) -> str:
    """Return the stored key for ``provider`` ('' when none is saved)."""
    from ..db import connect
    try:
        with connect(db_path) as c:
            row = c.execute(
                "SELECT api_key FROM llm_provider_keys WHERE provider=?",
                (provider,),
            ).fetchone()
    except Exception:
        return ""
    if row is None:
        return ""
    raw = row["api_key"] or ""
    if raw == _KEYRING_SENTINEL:
        kr = _keyring()
        if not kr:
            return ""
        return kr.get_password(_KEYRING_SERVICE, _provider_keyring_user(provider)) or ""
    return raw


@dataclass
class ResolvedBackend:
    """Everything needed to build a backend, after applying precedence."""
    provider: Provider
    model: str
    base_url: str
    api_key: str
    source: str  # "settings" | "env" | "default"

    @property
    def signature(self) -> tuple:
        """Identity used to detect changes for hot-reload."""
        return (self.provider.id, self.model, self.base_url, self.api_key)


def _env_first(names: tuple[str, ...]) -> str:
    import os
    for n in names:
        v = os.environ.get(n, "").strip()
        if v:
            return _ollama_url(v) if n == "OLLAMA_HOST" else v
    return ""


def _ollama_url(host: str) -> str:
    """OLLAMA_HOST is written for the server: "0.0.0.0" (listen everywhere) or
    "127.0.0.1:11434". Turn it into an address a client can call."""
    scheme, sep, rest = host.partition("://")
    if not sep:
        scheme, rest = "http", host
    rest = rest.rstrip("/")
    name, _, port = rest.partition(":") if not rest.startswith("[") else (rest, "", "")
    if name in ("", "0.0.0.0"):
        name = "127.0.0.1"
    if not port and not sep and not name.startswith("["):
        port = "11434"
    return f"{scheme}://{name}{':' + port if port else ''}"


def local_programs_allowed(db_path: Path | None) -> bool:
    """May this company start programs on this machine?

    The account-based providers do, on the machine owner's account. Playground
    visitors must not get that, so it follows the switch that already keeps
    their agents from running code. Unreadable config means no.
    """
    if db_path is None:
        return True
    from ..config import may_run_code
    return may_run_code(db_path.parent.parent)


def _env_key(provider: Provider, base_url: str, db_path: Path | None) -> str:
    """The provider's key from the environment.

    On a playground that key is the host's. It may serve a visitor's company at
    the provider's own address, never at an address the visitor typed in.
    """
    import os
    from ..config import is_hosted
    if not provider.key_env:
        return ""
    if (db_path is not None and is_hosted(db_path.parent.parent)
            and base_url.rstrip("/") != provider.base_url.rstrip("/")):
        return ""
    return os.environ.get(provider.key_env, "")


def _permitted(provider: Provider, db_path: Path | None) -> Provider:
    if provider.kind == "cli" and not local_programs_allowed(db_path):
        return UNCONFIGURED
    return provider


def resolve_provider(provider_id: str) -> ResolvedBackend:
    """Resolve a provider from its registry defaults + its env key (no DB)."""
    import os
    provider = get_provider(provider_id) or UNCONFIGURED
    api_key = os.environ.get(provider.key_env, "") if provider.key_env else ""
    return ResolvedBackend(
        provider=provider,
        model=_env_first(provider.model_env) or provider.default_model,
        base_url=_env_first(provider.base_url_env) or provider.base_url,
        api_key=api_key, source="named",
    )


def resolve_for_form(
    db_path: Path | None,
    provider: str,
    base_url: str = "",
    api_key: str = "",
) -> ResolvedBackend:
    """Resolve a backend from in-progress Settings form values (pre-save).

    Key precedence: form field → saved default key (same provider) →
    per-provider key store → env key. Lets the UI list models / test a
    provider before the settings are saved, and gives model tiers their keys.
    """
    p = _permitted(get_provider(provider) or UNCONFIGURED, db_path)
    key = api_key or ""
    model = _env_first(p.model_env) or p.default_model
    url = _env_first(p.base_url_env) or p.base_url
    if db_path:
        saved = load_llm_settings(db_path)
        if saved and saved.provider == p.id:
            # Same address as the running company uses. Sending the saved key to
            # whatever OPENAI_BASE_URL points at would hand it to someone else.
            url = saved.base_url or p.base_url
            if saved.api_key and not key:
                key = saved.api_key
            # A tier with no explicit model must run on the model the founder
            # actually chose in Settings, not the shipped provider default —
            # otherwise "model:"-less tiers silently discard the saved choice
            # (and break outright when the shipped default loses free quota).
            if saved.model:
                model = saved.model
        if not key:
            key = load_provider_key(db_path, p.id)
    if not key:
        key = _env_key(p, base_url or url, db_path)
    return ResolvedBackend(
        provider=p, model=model,
        base_url=(base_url or url), api_key=key, source="form",
    )


def resolve_backend(
    db_path: Path | None,
    *,
    default_backend: str = "",
) -> ResolvedBackend:
    """Resolve the effective provider/model/key, applying the documented precedence.

    When nothing has been configured anywhere (no saved settings, no env
    backend, no config default), the UNCONFIGURED sentinel is returned — the
    gateway builds it into a backend that fails every call with a clear
    "connect a provider" message, and the dashboard renders a setup prompt.
    """
    import os

    settings = load_llm_settings(db_path) if db_path else None
    if settings and get_provider(settings.provider):
        source = "settings"
        provider_id = settings.provider
    else:
        env_backend = os.environ.get("AI_ORGANISM_BACKEND")
        if env_backend and get_provider(env_backend):
            source, provider_id, settings = "env", env_backend, None
        else:
            source, provider_id, settings = "default", default_backend, None

    provider = _permitted(get_provider(provider_id) or UNCONFIGURED, db_path)

    # Saved settings are explicit, so env vars only fill in when there are none.
    env_model = _env_first(provider.model_env) if settings is None else ""
    env_url = _env_first(provider.base_url_env) if settings is None else ""
    model = ((settings.model if settings and settings.model else "")
             or env_model or provider.default_model)
    base_url = ((settings.base_url if settings and settings.base_url else "")
                or env_url or provider.base_url)
    api_key = (settings.api_key if settings and settings.api_key else "")
    if not api_key:
        api_key = _env_key(provider, base_url, db_path)

    return ResolvedBackend(
        provider=provider, model=model, base_url=base_url,
        api_key=api_key, source=source,
    )

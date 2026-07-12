"""Playground accounts: email + password sign-in for tenant ownership.

Kept companies hold real secrets — provider API keys, GitHub tokens — so
a bookmarkable capability link is not a strong enough key to them. An
account is: whoever proves the password owns the company, from any
browser, forever.

Deliberately small and dependency-free:

  * Passwords are hashed with scrypt (stdlib, OpenSSL-backed), falling
    back to PBKDF2-HMAC-SHA256 on builds without scrypt. The scheme is
    recorded inside the stored hash, so both verify forever.
  * Sessions are opaque 256-bit tokens carried by an HttpOnly cookie.
    The database stores only the SHA-256 of each token — a leaked
    accounts DB does not yield usable sessions.
  * A small in-memory throttle (5 failures → 60 s lockout per email)
    blunts online password guessing.

The store lives in its own sqlite file at the playground root. It is not
a tenant database and holds no company data — which company belongs to
which email lives in each tenant's playground.json metadata.

There is no email verification and no reset flow (the playground sends
no mail). A forgotten password is an operator errand: delete the user's
row from accounts.sqlite and let them sign up again — tenant ownership
metadata is keyed by email, so a re-signup with the same address regains
the same companies.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_MAX_FAILS = 5
_LOCK_SECONDS = 60.0
_CACHE_SECONDS = 30.0  # session lookups are per-request on owned tenants

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    email          TEXT PRIMARY KEY,
    password_hash  TEXT NOT NULL,
    created_ts     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_sha256   TEXT PRIMARY KEY,
    email          TEXT NOT NULL,
    created_ts     TEXT NOT NULL,
    expires_ts     TEXT NOT NULL
);
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat(timespec="seconds")


class AccountError(ValueError):
    """User-facing refusal (bad email, taken, wrong password, lockout)."""


# ---- password hashing -------------------------------------------------------


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    try:
        dk = hashlib.scrypt(password.encode("utf-8"), salt=salt,
                            n=2 ** 14, r=8, p=1, dklen=32)
        return f"scrypt$16384$8$1${salt.hex()}${dk.hex()}"
    except (AttributeError, ValueError):  # no OpenSSL scrypt on this build
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 600_000)
        return f"pbkdf2$600000${salt.hex()}${dk.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        parts = stored.split("$")
        want = bytes.fromhex(parts[-1])
        if parts[0] == "scrypt":
            _, n, r, p, salt_hex, _ = parts
            dk = hashlib.scrypt(password.encode("utf-8"),
                                salt=bytes.fromhex(salt_hex),
                                n=int(n), r=int(r), p=int(p), dklen=len(want))
        elif parts[0] == "pbkdf2":
            _, iters, salt_hex, _ = parts
            dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                     bytes.fromhex(salt_hex), int(iters))
        else:
            return False
        return hmac.compare_digest(dk, want)
    except (AttributeError, ValueError, IndexError):
        return False


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    """Verified against when the email is unknown, so a login attempt
    costs the same whether or not the account exists."""
    return _hash_password(secrets.token_hex(16))


# ---- the store ---------------------------------------------------------------


class AccountStore:
    def __init__(self, db_path: Path, *, session_ttl_days: float = 30.0) -> None:
        self.db_path = Path(db_path)
        self.session_ttl_days = float(session_ttl_days)
        self._lock = threading.Lock()
        self._throttle: dict[str, tuple[int, float]] = {}      # email -> (fails, locked_until)
        self._session_cache: dict[str, tuple[str, float]] = {}  # token -> (email, fresh_until)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        con = self._connect()
        try:
            con.executescript(_SCHEMA)
        finally:
            con.close()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        return con

    @staticmethod
    def normalize(email: str) -> str:
        return (email or "").strip().lower()

    # ---- users ---------------------------------------------------------

    def create_user(self, email: str, password: str) -> str:
        email = self.normalize(email)
        if not (3 <= len(email) <= 254) or not _EMAIL_RE.fullmatch(email):
            raise AccountError("That doesn't look like an email address.")
        if not 8 <= len(password) <= 128:
            raise AccountError("Passwords are 8–128 characters.")
        con = self._connect()
        try:
            with con:
                con.execute(
                    "INSERT INTO users(email, password_hash, created_ts) "
                    "VALUES(?, ?, ?)",
                    (email, _hash_password(password), _now_iso()))
        except sqlite3.IntegrityError:
            raise AccountError(
                "That email already has an account — sign in instead.") from None
        finally:
            con.close()
        return email

    def authenticate(self, email: str, password: str) -> str:
        """Return the normalized email on success, "" on a wrong pair.

        Raises AccountError while an email is locked out.
        """
        email = self.normalize(email)
        with self._lock:
            fails, until = self._throttle.get(email, (0, 0.0))
            if fails >= _MAX_FAILS and time.monotonic() < until:
                raise AccountError(
                    "Too many attempts — wait a minute and try again.")
        con = self._connect()
        try:
            row = con.execute(
                "SELECT password_hash FROM users WHERE email = ?",
                (email,)).fetchone()
        finally:
            con.close()
        ok = _verify_password(
            password, row["password_hash"] if row else _dummy_hash())
        if row is None:
            ok = False  # the dummy verify above only equalizes timing
        with self._lock:
            if ok:
                self._throttle.pop(email, None)
            else:
                fails, _ = self._throttle.get(email, (0, 0.0))
                self._throttle[email] = (fails + 1,
                                         time.monotonic() + _LOCK_SECONDS)
        return email if ok else ""

    # ---- sessions --------------------------------------------------------

    def create_session(self, email: str) -> str:
        token = secrets.token_urlsafe(32)
        expires = _now() + timedelta(days=self.session_ttl_days)
        con = self._connect()
        try:
            with con:
                con.execute("DELETE FROM sessions WHERE expires_ts < ?",
                            (_now_iso(),))
                con.execute(
                    "INSERT INTO sessions(token_sha256, email, created_ts, "
                    "expires_ts) VALUES(?, ?, ?, ?)",
                    (hashlib.sha256(token.encode()).hexdigest(),
                     self.normalize(email), _now_iso(),
                     expires.isoformat(timespec="seconds")))
        finally:
            con.close()
        return token

    def session_email(self, token: str) -> str:
        """Whose session is this? "" when missing, bogus, or expired."""
        if not token:
            return ""
        now = time.monotonic()
        with self._lock:
            hit = self._session_cache.get(token)
            if hit and hit[1] > now:
                return hit[0]
        con = self._connect()
        try:
            row = con.execute(
                "SELECT email, expires_ts FROM sessions WHERE token_sha256 = ?",
                (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
        finally:
            con.close()
        email = ""
        if row is not None:
            try:
                if datetime.fromisoformat(row["expires_ts"]) > _now():
                    email = row["email"]
            except ValueError:
                pass
        if email:
            with self._lock:
                if len(self._session_cache) > 512:
                    self._session_cache.clear()
                self._session_cache[token] = (email, now + _CACHE_SECONDS)
        return email

    def end_session(self, token: str) -> None:
        with self._lock:
            self._session_cache.pop(token, None)
        if not token:
            return
        con = self._connect()
        try:
            with con:
                con.execute("DELETE FROM sessions WHERE token_sha256 = ?",
                            (hashlib.sha256(token.encode()).hexdigest(),))
        finally:
            con.close()

"""Cross-company federation over HTTP.

Two AI Organism instances can trade work across the wire:

  * Instance A registers Instance B as a peer (`federation_peers` row with
    a bearer token, base URL).
  * Instance A's CEO (or pack-equivalent) calls the `federation.send` tool,
    which posts a directive to B's `/api/v1/federation/directive` endpoint.
    B accepts it, creates a `directive` message to its top-rank agent, and
    returns a `request_id`.
  * B's runtime processes the directive on its next ticks. A's runtime can
    poll `/api/v1/federation/result/<request_id>` to fetch the response,
    which gets surfaced as a message in A's bus.

The HTTP API lives in `ai_organism.web.app`; this module owns the registry helpers
and the outbound client (`FederationClient`). Tests use FastAPI's `TestClient`
so no real ports are opened.

Auth: bearer token. Each peer has its own token; the receiving side stores
the token and validates the `Authorization: Bearer <token>` header. Tokens
are never written to audit_log in plaintext (a SHA-256 prefix is logged).
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..bus import MessageBus
from ..db import connect
from ..util import now_iso, transaction, write_audit

logger = logging.getLogger(__name__)

# HTTP timeout (seconds) for outbound federation calls to peer instances.
_HTTP_TIMEOUT_S = 10.0


def _token_hash(tok: str) -> str:
    return hashlib.sha256(tok.encode("utf-8")).hexdigest()[:16]


def generate_token() -> str:
    return "aiorg_" + secrets.token_urlsafe(24)


@dataclass
class FederationPeer:
    id: int
    name: str
    base_url: str
    token: str
    added_ts: str
    status: str
    # Hardening fields; optional so older rows still load.
    hmac_secret: str | None = None
    rate_limit_per_min: int = 60
    bucket_tokens: float | None = None
    bucket_ts: float | None = None


def _peer_from_row(row: Any) -> FederationPeer:
    """Build a FederationPeer from a sqlite row, ignoring unknown columns.

    Schema may grow; legacy callers should keep working.
    """
    d = dict(row)
    keys = {
        "id", "name", "base_url", "token", "added_ts", "status",
        "hmac_secret", "rate_limit_per_min", "bucket_tokens", "bucket_ts",
    }
    return FederationPeer(**{k: v for k, v in d.items() if k in keys})


def add_peer(*, db_path: Path, name: str, base_url: str, token: str) -> FederationPeer:
    with connect(db_path) as c:
        with transaction(c):
            existing = c.execute(
                "SELECT id FROM federation_peers WHERE name=?", (name,)
            ).fetchone()
            if existing:
                raise ValueError(f"peer {name!r} already exists")
            cur = c.execute(
                "INSERT INTO federation_peers (name, base_url, token, added_ts, status) "
                "VALUES (?, ?, ?, ?, 'active')",
                (name, base_url.rstrip("/"), token, now_iso()),
            )
            pid = int(cur.lastrowid or 0)
            write_audit(
                c, event="federation.peer.added", actor_id=None,
                payload={"peer_id": pid, "name": name, "base_url": base_url,
                         "token_hash": _token_hash(token)},
            )
        row = c.execute(
            "SELECT * FROM federation_peers WHERE id=?", (pid,)
        ).fetchone()
    return _peer_from_row(row)


def list_peers(db_path: Path) -> list[FederationPeer]:
    with connect(db_path) as c:
        rows = c.execute(
            "SELECT * FROM federation_peers ORDER BY id"
        ).fetchall()
    return [_peer_from_row(r) for r in rows]


def get_peer(db_path: Path, name: str) -> FederationPeer | None:
    with connect(db_path) as c:
        row = c.execute(
            "SELECT * FROM federation_peers WHERE name=?", (name,)
        ).fetchone()
    return _peer_from_row(row) if row else None


# ---------------------------------------------------------------------------
# Outbound client
# ---------------------------------------------------------------------------


class _Response:
    """Minimal duck-typed response (.status_code + .json())."""

    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> Any:
        return self._payload


class FederationClient:
    """Outbound HTTP client for a single peer.

    Pluggable transport (`post`/`get` callables) so tests can swap in a
    `TestClient` for the receiving company's ASGI app without any network.
    Production callers pass `httpx.Client.post`/`httpx.Client.get`.
    """

    def __init__(
        self,
        *,
        peer: FederationPeer,
        post: Callable[..., Any] | None = None,
        get: Callable[..., Any] | None = None,
    ) -> None:
        self.peer = peer
        self._post = post
        self._get = get

    @classmethod
    def httpx(cls, peer: FederationPeer) -> "FederationClient":
        try:
            import httpx  # noqa: F401
        except ImportError as e:
            raise RuntimeError(
                "httpx not available; install ai-organism[dashboard] (or httpx itself) "
                "to enable real federation transport."
            ) from e
        import httpx
        client = httpx.Client(timeout=_HTTP_TIMEOUT_S)
        return cls(peer=peer, post=client.post, get=client.get)

    def _headers(self, body: str | None = None) -> dict[str, str]:
        h = {"Authorization": f"Bearer {self.peer.token}"}
        secret = getattr(self.peer, "hmac_secret", None)
        if secret and body is not None:
            import time as _time
            nonce = uuid.uuid4().hex
            ts = f"{_time.time():.3f}"
            sig = _hmac_sign(secret, body=body, nonce=nonce, ts=ts)
            h["X-AI-ORGANISM-Nonce"] = nonce
            h["X-AI-ORGANISM-Timestamp"] = ts
            h["X-AI-ORGANISM-Signature"] = sig
        return h

    def _do_post(self, url: str, json_body: dict[str, Any]) -> _Response:
        if self._post is None:
            raise RuntimeError("FederationClient has no transport configured")
        # Serialize once with stable encoding so server-side HMAC verification
        # sees the exact same bytes.
        body_str = json.dumps(json_body, ensure_ascii=False, sort_keys=True,
                              separators=(",", ":"))
        headers = self._headers(body=body_str)
        # When HMAC is in use, send pre-serialized content so the server
        # verifies the same bytes; otherwise let the transport encode.
        if "X-AI-ORGANISM-Signature" in headers:
            headers["Content-Type"] = "application/json"
            resp = self._post(url, content=body_str, headers=headers)
        else:
            resp = self._post(url, json=json_body, headers=headers)
        try:
            payload = resp.json()
        except Exception:
            payload = {}
        return _Response(resp.status_code, payload)

    def _do_get(self, url: str) -> _Response:
        if self._get is None:
            raise RuntimeError("FederationClient has no transport configured")
        resp = self._get(url, headers=self._headers())
        try:
            payload = resp.json()
        except Exception:
            payload = {}
        return _Response(resp.status_code, payload)

    def ping(self) -> _Response:
        return self._do_post(f"{self.peer.base_url}/api/v1/federation/ping", {})

    def send_directive(self, *, body: str, subject: str | None = None) -> _Response:
        return self._do_post(
            f"{self.peer.base_url}/api/v1/federation/directive",
            {"body": body, "subject": subject or "Federated directive"},
        )

    def get_result(self, request_id: str) -> _Response:
        return self._do_get(
            f"{self.peer.base_url}/api/v1/federation/result/{request_id}"
        )


# ---------------------------------------------------------------------------
# Outbox helpers (used by the federation.send tool & CLI)
# ---------------------------------------------------------------------------


def record_outbox(
    *, db_path: Path, peer: FederationPeer, kind: str, payload: dict[str, Any],
    request_id: str | None = None,
) -> int:
    with connect(db_path) as c:
        with transaction(c):
            cur = c.execute(
                "INSERT INTO federation_outbox (ts, peer_id, kind, payload_json, status, request_id) "
                "VALUES (?, ?, ?, ?, 'pending', ?)",
                (now_iso(), peer.id, kind,
                 json.dumps(payload, ensure_ascii=False, sort_keys=True),
                 request_id),
            )
            return int(cur.lastrowid or 0)


def update_outbox(
    *, db_path: Path, outbox_id: int, status: str, response: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> None:
    body = json.dumps(response, ensure_ascii=False, sort_keys=True) if response else None
    with connect(db_path) as c:
        with transaction(c):
            c.execute(
                "UPDATE federation_outbox SET status=?, response_json=COALESCE(?, response_json), "
                "request_id=COALESCE(?, request_id) WHERE id=?",
                (status, body, request_id, outbox_id),
            )


def send_directive_via(
    *,
    db_path: Path,
    peer: FederationPeer,
    body: str,
    subject: str | None,
    client: FederationClient,
    sender_id: str | None,
) -> tuple[int, str | None, dict[str, Any]]:
    """End-to-end: insert an outbox row, hit the peer, persist the response.

    Returns (outbox_id, request_id, response_payload).
    """
    outbox_id = record_outbox(
        db_path=db_path, peer=peer, kind="directive",
        payload={"body": body, "subject": subject or "Federated directive"},
    )
    try:
        resp = client.send_directive(body=body, subject=subject)
    except Exception as e:  # noqa: BLE001
        update_outbox(db_path=db_path, outbox_id=outbox_id, status="error",
                      response={"error": f"{type(e).__name__}: {e}"})
        with connect(db_path) as c:
            write_audit(c, event="federation.error", actor_id=sender_id,
                        payload={"outbox_id": outbox_id, "peer": peer.name,
                                 "error": f"{type(e).__name__}: {e}"})
        raise
    payload = resp.json() if isinstance(resp.json(), dict) else {}
    if resp.status_code != 200 or not payload.get("accepted"):
        update_outbox(db_path=db_path, outbox_id=outbox_id, status="error",
                      response={"status_code": resp.status_code, "body": payload})
        with connect(db_path) as c:
            write_audit(c, event="federation.error", actor_id=sender_id,
                        payload={"outbox_id": outbox_id, "peer": peer.name,
                                 "status_code": resp.status_code,
                                 "body_preview": json.dumps(payload)[:200]})
        return outbox_id, None, payload
    request_id = payload.get("request_id")
    update_outbox(db_path=db_path, outbox_id=outbox_id, status="sent",
                  response=payload, request_id=request_id)
    with connect(db_path) as c:
        write_audit(c, event="federation.send", actor_id=sender_id,
                    payload={"outbox_id": outbox_id, "peer": peer.name,
                             "request_id": request_id,
                             "subject": subject or ""})
    return outbox_id, request_id, payload


# ---------------------------------------------------------------------------
# Receiver-side helpers (used by ai_organism.web.app)
# ---------------------------------------------------------------------------


def _peer_by_token(db_path: Path, token: str) -> FederationPeer | None:
    """Constant-time bearer lookup.

    We fetch all active peers and compare each token with
    ``secrets.compare_digest`` to defeat timing attacks. The peer table is
    expected to be small (≤ a few hundred rows in any realistic deployment),
    so a linear scan is fine.
    """
    with connect(db_path) as c:
        rows = c.execute(
            "SELECT * FROM federation_peers WHERE status='active'"
        ).fetchall()
    for row in rows:
        candidate = row["token"] or ""
        if secrets.compare_digest(candidate, token):
            return _peer_from_row(row)
    return None


# ---- federation hardening ------------------------------------------------

import hmac as _hmac
import time as _time


def _hmac_sign(secret: str, *, body: str, nonce: str, ts: str) -> str:
    """Compute HMAC-SHA256 hex over `ts.nonce.body` with the shared secret."""
    msg = f"{ts}.{nonce}.{body}".encode("utf-8")
    return _hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _hmac_verify(secret: str, signature: str, *, body: str,
                 nonce: str, ts: str, max_skew_s: int = 300) -> tuple[bool, str]:
    if not signature:
        return False, "missing signature"
    if not nonce or not ts:
        return False, "missing nonce or ts"
    try:
        ts_f = float(ts)
    except ValueError:
        return False, "ts not numeric"
    skew = abs(_time.time() - ts_f)
    if skew > max_skew_s:
        return False, f"clock skew {skew:.0f}s > {max_skew_s}s"
    expected = _hmac_sign(secret, body=body, nonce=nonce, ts=ts)
    if not _hmac.compare_digest(expected, signature):
        return False, "signature mismatch"
    return True, "ok"


def _record_replay(db_path: Path, *, request_id: str,
                   peer_id: int) -> bool:
    """Record a request_id/nonce in federation_seen. Returns False on replay."""
    with connect(db_path) as c:
        try:
            c.execute(
                "INSERT INTO federation_seen (request_id, peer_id, ts) "
                "VALUES (?, ?, ?)",
                (request_id, peer_id, now_iso()),
            )
            return True
        except Exception:  # noqa: BLE001
            return False


def _consume_rate_token(db_path: Path, peer: FederationPeer,
                        default_per_min: int = 60) -> bool:
    """Token-bucket rate limiter per peer. Returns True if a token was taken."""
    now = _time.time()
    rate = peer.rate_limit_per_min or default_per_min
    if rate <= 0:
        return True  # rate-limit disabled for this peer
    capacity = float(rate)
    refill_per_s = capacity / 60.0
    with connect(db_path) as c:
        with transaction(c):
            row = c.execute(
                "SELECT bucket_tokens, bucket_ts FROM federation_peers WHERE id=?",
                (peer.id,),
            ).fetchone()
            tokens = row["bucket_tokens"] if row and row["bucket_tokens"] is not None else capacity
            ts = row["bucket_ts"] if row and row["bucket_ts"] is not None else now
            elapsed = max(0.0, now - float(ts))
            tokens = min(capacity, float(tokens) + elapsed * refill_per_s)
            if tokens < 1.0:
                c.execute(
                    "UPDATE federation_peers SET bucket_tokens=?, bucket_ts=? WHERE id=?",
                    (tokens, now, peer.id),
                )
                return False
            tokens -= 1.0
            c.execute(
                "UPDATE federation_peers SET bucket_tokens=?, bucket_ts=? WHERE id=?",
                (tokens, now, peer.id),
            )
    return True


def authenticate_request(
    *,
    db_path: Path,
    auth_header: str | None,
    raw_body: bytes,
    sig_header: str | None,
    nonce_header: str | None,
    ts_header: str | None,
    hmac_required: bool,
    max_body_bytes: int,
) -> tuple[FederationPeer | None, str]:
    """Full inbound auth: bearer + (optional) HMAC + body cap.

    Returns (peer, error_reason). peer is None on failure.
    """
    if len(raw_body) > max_body_bytes:
        return None, f"body too large ({len(raw_body)} > {max_body_bytes})"
    peer = authenticate(db_path, auth_header)
    if peer is None:
        return None, "invalid or missing bearer token"
    if hmac_required or peer.hmac_secret:
        if not peer.hmac_secret:
            return None, "hmac required but no secret configured for peer"
        ok, why = _hmac_verify(
            peer.hmac_secret, sig_header or "",
            body=raw_body.decode("utf-8", errors="replace"),
            nonce=nonce_header or "", ts=ts_header or "",
        )
        if not ok:
            return None, f"hmac: {why}"
        # Replay protection: nonce must be unique per peer.
        if not _record_replay(db_path, request_id=nonce_header or "",
                              peer_id=peer.id):
            return None, "replay: nonce reused"
    else:
        # Bearer-only mode: authenticated, but with no HMAC there is no nonce
        # and therefore no replay protection — a captured request can be
        # resent. Set the peer's hmac_secret or federation_hmac_required=true
        # for replay-safe federation.
        logger.warning(
            "federation peer %r authenticated by bearer token only; no HMAC/"
            "replay protection (set hmac_secret or federation_hmac_required)",
            peer.name,
        )
    if not _consume_rate_token(db_path, peer):
        return None, "rate-limited"
    return peer, "ok"


def authenticate(db_path: Path, header_value: str | None) -> FederationPeer | None:
    """Validate `Authorization: Bearer <token>`, return the matching peer or None."""
    if not header_value:
        return None
    parts = header_value.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return _peer_by_token(db_path, parts[1].strip())


def receive_directive(
    *, db_path: Path, peer: FederationPeer, body: str, subject: str | None,
    bus: MessageBus,
) -> tuple[str, int]:
    """Land a directive into the local bus + federation_inbox. Returns (request_id, message_id)."""
    request_id = uuid.uuid4().hex
    # Top-rank active agent; if none, address the Founder (recipient_id=None).
    with connect(db_path) as c:
        row = c.execute(
            "SELECT id FROM agents WHERE status='active' ORDER BY rank, hire_date LIMIT 1"
        ).fetchone()
    recipient = row["id"] if row else None
    msg_id = bus.send(
        sender_id=None, recipient_id=recipient, kind="directive",
        subject=f"[fed:{peer.name}] {subject or 'Federated directive'}"[:200],
        body=body,
    )
    payload = json.dumps(
        {"body": body, "subject": subject, "from_peer": peer.name, "request_id": request_id},
        ensure_ascii=False, sort_keys=True,
    )
    with connect(db_path) as c:
        with transaction(c):
            c.execute(
                "INSERT INTO federation_inbox (ts, peer_name, peer_id, kind, request_id, payload_json, message_id) "
                "VALUES (?, ?, ?, 'directive', ?, ?, ?)",
                (now_iso(), peer.name, peer.id, request_id, payload, msg_id),
            )
            write_audit(
                c, event="federation.recv", actor_id=None,
                payload={"peer": peer.name, "request_id": request_id,
                         "subject": subject or "", "message_id": msg_id},
            )
    return request_id, msg_id


def lookup_result(*, db_path: Path, request_id: str,
                  peer: FederationPeer | None = None) -> dict[str, Any]:
    """Find the most recent reply emitted on top of the federated directive.

    When ``peer`` is provided, the request_id must have been issued by
    that peer — otherwise return ``not_found`` (do not leak whether the
    request_id exists for some other peer). Callers in the HTTP layer always
    pass the authenticated peer; legacy callers (CLI/tests) can omit it.

    Strategy: locate the message_id we landed for `request_id`. Any subsequent
    message whose `in_reply_to` chains back to it (or is a `report` from the
    directive's recipient and is newer) is returned. We keep this simple: any
    `report`/`message` from the recipient (or any message tagged with the
    `request_id` in its body marker) qualifies.
    """
    with connect(db_path) as c:
        row = c.execute(
            "SELECT message_id, peer_id FROM federation_inbox WHERE request_id=?",
            (request_id,),
        ).fetchone()
        if row is None or row["message_id"] is None:
            return {"status": "not_found"}
        if peer is not None and row["peer_id"] is not None and int(row["peer_id"]) != int(peer.id):
            # Another peer issued this directive; do not disclose its result.
            return {"status": "not_found"}
        directive_msg_id = int(row["message_id"])

        directive = c.execute(
            "SELECT id, ts, recipient_id FROM messages WHERE id=?",
            (directive_msg_id,),
        ).fetchone()
        if directive is None:
            return {"status": "not_found"}
        recipient_id = directive["recipient_id"]
        directive_ts = directive["ts"]

        # Strict mode — only count replies that explicitly chain back via
        # `in_reply_to`. The looser "any report from the
        # recipient after directive_ts" fallback could leak a reply that
        # was actually sent in response to *another* directive that
        # happened to land in the same window.
        reply = c.execute(
            "SELECT id, ts, sender_id, kind, subject, body FROM messages "
            "WHERE in_reply_to=? ORDER BY id ASC LIMIT 1",
            (directive_msg_id,),
        ).fetchone()
        if reply is None:
            return {"status": "pending", "request_id": request_id,
                    "directive_message_id": directive_msg_id}
    return {
        "status": "ready",
        "request_id": request_id,
        "directive_message_id": directive_msg_id,
        "message_id": int(reply["id"]),
        "ts": reply["ts"],
        "from": reply["sender_id"],
        "kind": reply["kind"],
        "subject": reply["subject"] or "",
        "body": reply["body"] or "",
    }

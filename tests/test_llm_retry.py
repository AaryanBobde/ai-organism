"""Retry-delay extraction for rate-limited LLM calls.

Gemini's OpenAI-compat endpoint sends no ``Retry-After`` header; the wait time
is only in the JSON error body ("Please retry in 37.1s."). Without reading it,
the exponential backoff (0.5s, 1s) never outlasts a per-minute quota window,
so every retry burns an attempt for nothing and the whole multi-step agent
turn dies on a transient 429.
"""
from __future__ import annotations

import httpx

from ai_organism.llm._http import _retry_after_seconds


def _resp(status: int, *, headers: dict | None = None, text: str = "") -> httpx.Response:
    return httpx.Response(
        status_code=status, headers=headers or {}, text=text,
        request=httpx.Request("POST", "https://example.test/chat/completions"),
    )


def test_header_wins() -> None:
    r = _resp(429, headers={"retry-after": "7"}, text="Please retry in 99s.")
    assert _retry_after_seconds(r) == 7.0


def test_gemini_body_hint_is_used() -> None:
    body = (
        '{"error": {"code": 429, "message": "You exceeded your current quota. '
        'Please retry in 37.117981952s.", "status": "RESOURCE_EXHAUSTED"}}'
    )
    got = _retry_after_seconds(_resp(429, text=body))
    assert got is not None
    assert 37.0 <= got <= 40.0  # suggested wait + a small cushion


def test_body_hint_is_capped() -> None:
    got = _retry_after_seconds(_resp(429, text="Please retry in 86400s."))
    assert got == 65.0  # a daily-quota hint must not stall the worker for hours


def test_no_hint_anywhere_falls_back_to_backoff() -> None:
    assert _retry_after_seconds(_resp(429, text="slow down")) is None


def test_body_only_parsed_for_429() -> None:
    assert _retry_after_seconds(_resp(503, text="Please retry in 10s.")) is None

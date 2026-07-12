"""Shared HTTP helpers for LLM backends: retry/backoff on transient failures.

The gateway already serializes calls and trips a circuit breaker after N
*consecutive* failures. This layer sits underneath: it retries a single call a
few times on transient errors (HTTP 429/5xx, timeouts, connection resets) with
exponential backoff + jitter, honoring ``Retry-After`` when present. Permanent
errors (4xx other than 429) are not retried.
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
import re
from typing import Awaitable, Callable

import httpx

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


def _retry_after_seconds(resp: httpx.Response) -> float | None:
    val = resp.headers.get("retry-after")
    if val:
        try:
            return max(0.0, float(val))  # delta-seconds form
        except ValueError:
            pass  # HTTP-date form: ignore, fall through to the body
    # Gemini's OpenAI-compat endpoint sends no Retry-After header — the wait
    # lives only in the JSON body ("Please retry in 37.1s." / RetryInfo).
    # Without it the exponential backoff (0.5s, 1s) never outlasts a
    # per-minute quota window and every retry is wasted.
    if resp.status_code == 429:
        try:
            m = re.search(r"retry in ([0-9.]+)\s*s", resp.text, re.IGNORECASE)
            if m:
                return min(65.0, max(0.0, float(m.group(1))) + 1.0)
        except Exception:  # noqa: BLE001 — body may be huge/absent/not text
            pass
    return None


async def request_with_retry(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    attempts: int | None = None,
    base_delay: float | None = None,
    max_delay: float = 30.0,
    **kwargs,
) -> httpx.Response:
    """Issue ``client.request(...)`` with retry on transient errors.

    Calls ``raise_for_status()``; the returned response is always 2xx/3xx.
    ``attempts`` counts total tries (default 3, env: AI_ORGANISM_LLM_RETRIES + 1).
    """
    if attempts is None:
        attempts = _env_int("AI_ORGANISM_LLM_RETRIES", 2) + 1
    attempts = max(1, attempts)
    if base_delay is None:
        base_delay = _env_float("AI_ORGANISM_LLM_RETRY_BASE_DELAY", 0.5)

    last_exc: Exception | None = None
    for i in range(attempts):
        delay: float | None = None
        try:
            resp = await client.request(method, url, **kwargs)
            if resp.status_code in _RETRYABLE_STATUS and i < attempts - 1:
                delay = _retry_after_seconds(resp)
                last_exc = httpx.HTTPStatusError(
                    f"transient {resp.status_code}", request=resp.request, response=resp,
                )
            else:
                resp.raise_for_status()
                return resp
        except (httpx.TimeoutException, httpx.TransportError) as e:
            last_exc = e
            if i >= attempts - 1:
                raise
        if delay is None:
            delay = min(max_delay, base_delay * (2 ** i))
        delay += random.uniform(0, base_delay)  # jitter
        logger.warning("transient LLM HTTP error (attempt %d/%d), retrying in %.1fs: %s",
                       i + 1, attempts, delay, last_exc)
        await asyncio.sleep(delay)

    # Exhausted retries on a retryable status: surface the final response error.
    assert last_exc is not None
    raise last_exc

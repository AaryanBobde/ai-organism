"""List available models for a provider, live, across every provider kind.

* openai-compatible  → ``GET {base_url}/models``        (OpenAI, Gemini compat,
                                                          DeepSeek, Kimi, GLM,
                                                          Qwen, local servers)
* anthropic          → ``GET {base_url}/v1/models``
* ollama             → ``GET {base_url}/api/tags``
* anything else      → static (the provider's default model, if any)

Returns a sorted list of model ids. Raises on transport/HTTP errors so callers
can fall back to the curated ``Provider.suggested_models``.
"""
from __future__ import annotations

import httpx

from .settings import ResolvedBackend

_TIMEOUT_S = 15.0


async def list_models(resolved: ResolvedBackend) -> list[str]:
    kind = resolved.provider.kind
    if kind not in ("openai", "anthropic", "ollama"):
        # Unconfigured or a registered custom kind: nothing live to query.
        dm = resolved.provider.default_model
        return [dm] if dm else []

    async with httpx.AsyncClient(timeout=_TIMEOUT_S) as client:
        if kind == "anthropic":
            url = f"{resolved.base_url.rstrip('/')}/v1/models"
            headers = {
                "x-api-key": resolved.api_key,
                "anthropic-version": "2023-06-01",
            }
            r = await client.get(url, headers=headers)
            r.raise_for_status()
            data = r.json()
            ids = [m.get("id") for m in (data.get("data") or []) if m.get("id")]
            return sorted(ids)

        if kind == "ollama":
            url = f"{resolved.base_url.rstrip('/')}/api/tags"
            r = await client.get(url)
            r.raise_for_status()
            data = r.json()
            names = [m.get("name") for m in (data.get("models") or []) if m.get("name")]
            return sorted(names)

        # openai-compatible
        url = f"{resolved.base_url.rstrip('/')}/models"
        headers = {}
        if resolved.api_key:
            headers["Authorization"] = f"Bearer {resolved.api_key}"
        r = await client.get(url, headers=headers)
        r.raise_for_status()
        data = r.json()
        # OpenAI shape: {"data": [{"id": ...}]}. Some servers return {"models": [...]}.
        items = data.get("data") or data.get("models") or []
        ids = []
        for m in items:
            if isinstance(m, dict):
                mid = m.get("id") or m.get("name")
            else:
                mid = m
            if mid:
                # Gemini's compat endpoint lists ids as "models/gemini-…" but
                # chat/completions wants the bare id.
                ids.append(mid.removeprefix("models/"))
        return sorted(ids)

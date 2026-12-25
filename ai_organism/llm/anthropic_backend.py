"""Native Anthropic Messages API backend.

Anthropic does not use the OpenAI ``/chat/completions`` shape: the system
prompt is a top-level field, ``max_tokens`` is required, and usage is reported
as ``input_tokens`` / ``output_tokens``. This backend translates an
:class:`LLMRequest` to the Messages API and back.

Config precedence (high → low): explicit constructor args → env vars.
"""
from __future__ import annotations

import os

import httpx

from .gateway import LLMRequest, LLMResponse

_DEFAULT_BASE_URL = "https://api.anthropic.com"
_DEFAULT_MODEL = "claude-opus-4-8"
_DEFAULT_VERSION = "2023-06-01"
_DEFAULT_TIMEOUT_S = 120.0


class AnthropicBackend:
    name = "anthropic"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
    ) -> None:
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY", "")
        self.base_url = (
            base_url or os.environ.get("ANTHROPIC_BASE_URL") or _DEFAULT_BASE_URL
        ).rstrip("/")
        self.model = model or os.environ.get("ANTHROPIC_MODEL") or _DEFAULT_MODEL
        self.version = os.environ.get("ANTHROPIC_VERSION", _DEFAULT_VERSION)
        try:
            self.timeout = float(
                os.environ.get("AI_ORGANISM_ANTHROPIC_TIMEOUT", str(_DEFAULT_TIMEOUT_S))
            )
        except ValueError:
            self.timeout = _DEFAULT_TIMEOUT_S
        if not self.api_key:
            raise RuntimeError(
                "ANTHROPIC_API_KEY not set. Add a key in the dashboard Settings "
                "page or export ANTHROPIC_API_KEY."
            )

    async def complete(self, req: LLMRequest) -> LLMResponse:
        # Anthropic only accepts user/assistant roles in `messages`; the system
        # prompt is a separate top-level field.
        messages = [
            {"role": m["role"], "content": m["content"]}
            for m in req.messages
            if m.get("role") in ("user", "assistant")
        ]
        payload: dict = {
            "model": self.model,
            "max_tokens": req.max_tokens,
            "messages": messages,
        }
        # No temperature: Claude Opus 4.7 and later answer a custom one with a
        # 400 error, which made every call fail on this provider's own default.
        if req.system:
            payload["system"] = req.system
        if req.stop:
            payload["stop_sequences"] = req.stop
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": self.version,
            "content-type": "application/json",
        }
        from ._http import request_with_retry
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                r = await request_with_retry(
                    client, "POST", f"{self.base_url}/v1/messages",
                    json=payload, headers=headers,
                )
                data = r.json()
        except httpx.HTTPStatusError as e:
            body = (e.response.text or "")[:500]
            raise RuntimeError(
                f"Anthropic returned {e.response.status_code} from "
                f"{self.base_url}/v1/messages (model={self.model!r}): {body}"
            ) from e
        # content is a list of blocks; concatenate the text blocks.
        text = "".join(
            block.get("text", "")
            for block in (data.get("content") or [])
            if block.get("type") == "text"
        )
        usage = data.get("usage") or {}
        return LLMResponse(
            text=text,
            prompt_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            truncated=data.get("stop_reason") == "max_tokens",
            raw=data,
        )

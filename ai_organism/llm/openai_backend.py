"""OpenAI-compatible chat completions backend."""
from __future__ import annotations

import os
import re

import httpx

from .gateway import LLMRequest, LLMResponse


_REASONING_RE = re.compile(r"^(o\d|gpt-5)")


class OpenAIBackend:
    """Configurable OpenAI-compatible ``/chat/completions`` backend.

    Serves OpenAI itself plus every OpenAI-compatible provider (Gemini's compat
    endpoint, DeepSeek, Kimi/Moonshot, GLM/Zhipu, Qwen/DashScope, local servers)
    by varying ``base_url`` / ``model`` / ``api_key``. Explicit constructor args
    win over env vars, so the dashboard Settings page can drive it directly.
    """

    name = "openai"

    _DEFAULT_BASE_URL = "https://api.openai.com/v1"
    _DEFAULT_MODEL = "gpt-4o-mini"
    _DEFAULT_TIMEOUT_S = 120.0

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        name: str | None = None,
        requires_key: bool = True,
    ) -> None:
        if name:
            self.name = name
        self.api_key = api_key if api_key is not None else os.environ.get("OPENAI_API_KEY", "")
        self.base_url = (
            base_url or os.environ.get("OPENAI_BASE_URL") or self._DEFAULT_BASE_URL
        ).rstrip("/")
        self.model = model or os.environ.get("OPENAI_MODEL") or self._DEFAULT_MODEL
        try:
            self.timeout = float(os.environ.get("AI_ORGANISM_OPENAI_TIMEOUT", str(self._DEFAULT_TIMEOUT_S)))
        except ValueError:
            self.timeout = self._DEFAULT_TIMEOUT_S
        # Only the real OpenAI endpoint requires a key by default; OpenAI-compatible
        # local servers (Ollama /v1, LM Studio, vLLM, llama.cpp) typically don't.
        # Providers pass requires_key explicitly via build_backend_from_settings.
        if requires_key and not self.api_key and self.base_url == self._DEFAULT_BASE_URL.rstrip("/"):
            raise RuntimeError(
                "OPENAI_API_KEY not set. Add a key in the dashboard Settings page, "
                "or for a local model use the 'local' or 'ollama' provider."
            )

    async def complete(self, req: LLMRequest) -> LLMResponse:
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": req.system}, *req.messages],
            "max_tokens": req.max_tokens,
            "temperature": req.temperature,
        }
        if "api.openai.com" in self.base_url and _REASONING_RE.match(self.model):
            # OpenAI's reasoning models reject both of these parameters.
            payload["max_completion_tokens"] = payload.pop("max_tokens")
            payload.pop("temperature")
        if "generativelanguage.googleapis.com" in self.base_url:
            # Gemini thinking models reason inside max_tokens; low effort
            # keeps the visible reply (and its tool calls) from being starved,
            # and makes agent turns markedly faster and cheaper.
            payload["reasoning_effort"] = "low"
        if req.stop:
            payload["stop"] = req.stop
        headers = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        from ._http import request_with_retry
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            r = await request_with_retry(
                client, "POST", f"{self.base_url}/chat/completions",
                json=payload, headers=headers,
            )
            data = r.json()
        text = data["choices"][0]["message"]["content"] or ""
        usage = data.get("usage") or {}
        return LLMResponse(
            text=text,
            prompt_tokens=usage.get("prompt_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
            truncated=data["choices"][0].get("finish_reason") == "length",
            raw=data,
        )

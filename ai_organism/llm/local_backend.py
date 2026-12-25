"""Local LLM backends.

Two flavors covering ~every local inference server in the wild:

* :class:`LocalOpenAIBackend` (name ``"local"``)
    OpenAI-compatible ``/v1/chat/completions``. The de-facto standard exposed
    by Ollama (``http://127.0.0.1:11434/v1``), LM Studio, llama.cpp's
    ``llama-server``, vLLM, LocalAI, text-generation-webui, KoboldCpp, etc.
    Unlike :class:`OpenAIBackend` this does **not** require an API key — local
    servers usually don't authenticate. A key is sent only if one is configured.

* :class:`OllamaBackend` (name ``"ollama"``)
    Native Ollama ``/api/chat`` endpoint. Slightly nicer error messages and
    access to ``keep_alive`` / per-request options without going through the
    compatibility shim.

Both are pure ``httpx`` so they pick up the same single-flight gateway lock
and budget/circuit-breaker enforcement as the hosted backends.
"""
from __future__ import annotations

import os

import httpx

from .gateway import LLMRequest, LLMResponse


_DEFAULT_LOCAL_BASE_URL = "http://127.0.0.1:11434/v1"  # Ollama's OpenAI-compat shim
_DEFAULT_LOCAL_MODEL = "llama3.2"
_DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
_DEFAULT_OLLAMA_MODEL = "llama3.2"
# HTTP read timeout (seconds) for local inference servers. Generous because
# cold model loads on CPU can take minutes. Override per-backend via the
# AI_ORGANISM_LOCAL_TIMEOUT / AI_ORGANISM_OLLAMA_TIMEOUT env vars.
_DEFAULT_TIMEOUT_S = 300.0


def _approx_tokens(text: str) -> int:
    # ~4 chars per token. Used only as a fallback when a server omits usage.
    return max(0, len(text) // 4)


class LocalOpenAIBackend:
    """OpenAI-compatible local server (Ollama /v1, LM Studio, vLLM, llama.cpp, ...)."""

    name = "local"

    def __init__(self) -> None:
        # Accept several env names so users coming from openai/ollama configs Just Work.
        self.base_url = (
            os.environ.get("AI_ORGANISM_LOCAL_BASE_URL")
            or os.environ.get("LOCAL_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or _DEFAULT_LOCAL_BASE_URL
        ).rstrip("/")
        self.model = (
            os.environ.get("AI_ORGANISM_LOCAL_MODEL")
            or os.environ.get("LOCAL_MODEL")
            or os.environ.get("OPENAI_MODEL")
            or _DEFAULT_LOCAL_MODEL
        )
        # Optional. Many local servers ignore it; some (LiteLLM, vLLM with auth) want it.
        self.api_key = (
            os.environ.get("AI_ORGANISM_LOCAL_API_KEY")
            or os.environ.get("LOCAL_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
            or ""
        )
        try:
            self.timeout = float(os.environ.get("AI_ORGANISM_LOCAL_TIMEOUT", str(_DEFAULT_TIMEOUT_S)))
        except ValueError:
            self.timeout = _DEFAULT_TIMEOUT_S

    async def complete(self, req: LLMRequest) -> LLMResponse:
        payload: dict = {
            "model": self.model,
            "messages": [{"role": "system", "content": req.system}, *req.messages],
            "max_tokens": req.max_tokens,
            "temperature": req.temperature,
            "stream": False,
        }
        if req.stop:
            payload["stop"] = req.stop
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        from ._http import request_with_retry
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                r = await request_with_retry(
                    client, "POST", f"{self.base_url}/chat/completions",
                    json=payload, headers=headers,
                )
                data = r.json()
        except httpx.ConnectError as e:
            raise RuntimeError(
                f"local LLM server unreachable at {self.base_url!r}: {e}. "
                f"Is your server running? "
                f"(Ollama: `ollama serve`; LM Studio: enable the local server; "
                f"llama.cpp: `llama-server -m model.gguf --host 127.0.0.1 --port 8080`.)"
            ) from e
        except httpx.HTTPStatusError as e:
            body = (e.response.text or "")[:500]
            raise RuntimeError(
                f"local LLM server returned {e.response.status_code} from "
                f"{self.base_url}/chat/completions (model={self.model!r}): {body}"
            ) from e
        text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
        usage = data.get("usage") or {}
        return LLMResponse(
            text=text,
            prompt_tokens=int(usage.get("prompt_tokens") or _approx_tokens(req.system) +
                              sum(_approx_tokens(m.get("content", "")) for m in req.messages)),
            output_tokens=int(usage.get("completion_tokens") or _approx_tokens(text)),
            truncated=(data.get("choices") or [{}])[0].get("finish_reason") == "length",
            raw=data,
        )


class OllamaBackend:
    """Native Ollama /api/chat backend.

    Use this when you want to talk Ollama directly (e.g. for ``keep_alive`` or
    when running Ollama without the OpenAI-compat shim). Otherwise the
    ``local`` backend pointed at Ollama's ``/v1`` works the same.
    """

    name = "ollama"

    def __init__(self) -> None:
        self.base_url = (
            os.environ.get("AI_ORGANISM_OLLAMA_BASE_URL")
            or os.environ.get("OLLAMA_HOST")
            or _DEFAULT_OLLAMA_BASE_URL
        ).rstrip("/")
        # Some users set OLLAMA_HOST to "127.0.0.1:11434" without scheme.
        if not self.base_url.startswith(("http://", "https://")):
            self.base_url = "http://" + self.base_url
        self.model = (
            os.environ.get("AI_ORGANISM_OLLAMA_MODEL")
            or os.environ.get("OLLAMA_MODEL")
            or _DEFAULT_OLLAMA_MODEL
        )
        self.keep_alive = os.environ.get("AI_ORGANISM_OLLAMA_KEEP_ALIVE", "5m")
        try:
            self.timeout = float(os.environ.get("AI_ORGANISM_OLLAMA_TIMEOUT", str(_DEFAULT_TIMEOUT_S)))
        except ValueError:
            self.timeout = _DEFAULT_TIMEOUT_S

    async def complete(self, req: LLMRequest) -> LLMResponse:
        options: dict = {
            "temperature": req.temperature,
            "num_predict": req.max_tokens,
        }
        if req.stop:
            options["stop"] = req.stop
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": req.system}, *req.messages],
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": options,
        }
        from ._http import request_with_retry
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                r = await request_with_retry(
                    client, "POST", f"{self.base_url}/api/chat", json=payload,
                )
                data = r.json()
        except httpx.ConnectError as e:
            raise RuntimeError(
                f"Ollama unreachable at {self.base_url!r}: {e}. "
                f"Start it with `ollama serve` (or set AI_ORGANISM_OLLAMA_BASE_URL)."
            ) from e
        except httpx.HTTPStatusError as e:
            body = (e.response.text or "")[:500]
            raise RuntimeError(
                f"Ollama returned {e.response.status_code} from {self.base_url}/api/chat "
                f"(model={self.model!r}): {body}. "
                f"If the model isn't pulled yet, run `ollama pull {self.model}`."
            ) from e
        msg = data.get("message") or {}
        text = msg.get("content") or ""
        # Ollama reports counts as prompt_eval_count / eval_count.
        prompt_tokens = int(data.get("prompt_eval_count") or _approx_tokens(req.system))
        output_tokens = int(data.get("eval_count") or _approx_tokens(text))
        return LLMResponse(
            text=text,
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
            raw=data,
        )

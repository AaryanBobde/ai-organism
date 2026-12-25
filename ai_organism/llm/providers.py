"""Registry of supported LLM providers.

A single source of truth shared by the gateway, the CLI and the dashboard
Settings page. Most hosted providers speak the OpenAI ``/chat/completions``
wire format, so they are served by one configurable
:class:`~ai_organism.llm.openai_backend.OpenAIBackend` pointed at a different
``base_url``. Anthropic uses its native Messages API; Ollama uses its native
``/api/chat``.

Adding a new OpenAI-compatible provider is usually a one-line entry here.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Provider:
    id: str                      # stable backend key (stored in settings)
    label: str                   # human label for the UI
    kind: str                    # "openai" | "anthropic" | "ollama" | "cli"
    default_model: str = ""
    base_url: str = ""           # OpenAI-compatible base (for kind == "openai")
    key_env: str = ""            # env var consulted when no UI key is set
    requires_key: bool = True
    # Env vars for the model and address, first match wins. Used when nothing is
    # saved in Settings.
    model_env: tuple[str, ...] = ()
    base_url_env: tuple[str, ...] = ()
    docs_url: str = ""           # where to get an API key
    notes: str = ""
    suggested_models: list[str] = field(default_factory=list)


# Order here drives the UI dropdown order.
PROVIDERS: dict[str, Provider] = {
    "anthropic": Provider(
        id="anthropic", label="Anthropic (Claude)", kind="anthropic",
        default_model="claude-opus-4-8",
        base_url="https://api.anthropic.com",
        key_env="ANTHROPIC_API_KEY",
        docs_url="https://console.anthropic.com/settings/keys",
        suggested_models=[
            "claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5",
            "claude-opus-4-8",
        ],
    ),
    "openai": Provider(
        id="openai", label="OpenAI (GPT)", kind="openai",
        default_model="gpt-4o-mini",
        base_url="https://api.openai.com/v1",
        key_env="OPENAI_API_KEY",
        model_env=("OPENAI_MODEL",), base_url_env=("OPENAI_BASE_URL",),
        docs_url="https://platform.openai.com/api-keys",
        suggested_models=["gpt-4o", "gpt-4o-mini", "o3-mini"],
    ),
    # The next two use an account instead of a key; see cli_backend.py.
    "claude-cli": Provider(
        id="claude-cli", label="Claude account (runs the claude command)", kind="cli",
        default_model="sonnet", requires_key=False,
        model_env=("AI_ORGANISM_CLAUDE_MODEL",),
        docs_url="https://code.claude.com/docs",
        notes="No key. Install Claude Code, run `claude` once in a terminal and sign in "
              "there. For your own use on this computer; counts against your plan.",
        suggested_models=["sonnet", "opus", "haiku"],
    ),
    "codex-cli": Provider(
        id="codex-cli", label="ChatGPT account (runs the codex command)", kind="cli",
        requires_key=False,
        model_env=("AI_ORGANISM_CODEX_MODEL",),
        docs_url="https://learn.chatgpt.com/docs/auth",
        notes="No key. Install Codex (`npm i -g @openai/codex`), run `codex login` and "
              "choose ChatGPT. Leave the model empty for your plan's default. For your "
              "own use on this computer; counts against your plan.",
    ),
    "gemini": Provider(
        id="gemini", label="Google Gemini", kind="openai",
        # The default must be a STABLE model the free tier serves generously.
        # Preview models get ~20 requests/day free (a multi-agent org burns
        # that in minutes and then every turn 429s); retired models (2.0-flash,
        # 2.5-flash-lite) 404 or lose free quota entirely.
        default_model="gemini-2.5-flash",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        key_env="GEMINI_API_KEY",
        docs_url="https://aistudio.google.com/app/apikey",
        notes="Free API keys from Google AI Studio — no credit card.",
        suggested_models=[
            "gemini-2.5-flash", "gemini-3.1-flash-lite", "gemini-3-flash-preview",
            "gemini-3-pro-preview",
        ],
    ),
    "deepseek": Provider(
        id="deepseek", label="DeepSeek", kind="openai",
        default_model="deepseek-chat",
        base_url="https://api.deepseek.com/v1",
        key_env="DEEPSEEK_API_KEY",
        docs_url="https://platform.deepseek.com/api_keys",
        suggested_models=["deepseek-chat", "deepseek-reasoner"],
    ),
    "kimi": Provider(
        id="kimi", label="Kimi (Moonshot)", kind="openai",
        default_model="kimi-k2-0711-preview",
        base_url="https://api.moonshot.ai/v1",
        key_env="MOONSHOT_API_KEY",
        docs_url="https://platform.moonshot.ai/console/api-keys",
        notes="Use https://api.moonshot.cn/v1 for the mainland-China endpoint.",
        suggested_models=["kimi-k2-0711-preview", "moonshot-v1-8k", "moonshot-v1-32k"],
    ),
    "glm": Provider(
        id="glm", label="GLM (Zhipu)", kind="openai",
        default_model="glm-4-plus",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        key_env="ZHIPUAI_API_KEY",
        docs_url="https://open.bigmodel.cn/usercenter/apikeys",
        suggested_models=["glm-4-plus", "glm-4", "glm-4-flash"],
    ),
    "qwen": Provider(
        id="qwen", label="Qwen (DashScope)", kind="openai",
        default_model="qwen-plus",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        key_env="DASHSCOPE_API_KEY",
        docs_url="https://bailian.console.aliyun.com/?apiKey=1",
        notes="Use dashscope-intl.aliyuncs.com for the international endpoint.",
        suggested_models=["qwen-plus", "qwen-max", "qwen-turbo"],
    ),
    "local": Provider(
        id="local", label="Local (OpenAI-compatible)", kind="openai",
        default_model="llama3.2",
        base_url="http://127.0.0.1:11434/v1",
        key_env="AI_ORGANISM_LOCAL_API_KEY",
        model_env=("AI_ORGANISM_LOCAL_MODEL", "LOCAL_MODEL"),
        base_url_env=("AI_ORGANISM_LOCAL_BASE_URL", "LOCAL_BASE_URL"),
        requires_key=False,
        notes="LM Studio, vLLM, llama.cpp, Ollama's /v1 shim, etc. No key needed.",
        suggested_models=["llama3.2", "qwen2.5", "mistral"],
    ),
    "ollama": Provider(
        id="ollama", label="Ollama (native)", kind="ollama",
        default_model="llama3.2",
        base_url="http://127.0.0.1:11434",
        model_env=("AI_ORGANISM_OLLAMA_MODEL", "OLLAMA_MODEL"),
        base_url_env=("AI_ORGANISM_OLLAMA_BASE_URL", "OLLAMA_HOST"),
        requires_key=False,
        docs_url="https://ollama.com/download",
        notes="Native /api/chat endpoint. Run `ollama serve`.",
        suggested_models=["llama3.2", "qwen2.5", "phi4"],
    ),
}


# Sentinel for "nothing configured yet". Deliberately NOT in PROVIDERS, so it
# never shows up in the Settings dropdown — resolve_* fall back to it when no
# provider has been chosen, and the gateway turns it into a backend whose only
# job is to fail with a clear "connect a provider" message.
UNCONFIGURED = Provider(
    id="", label="Not configured", kind="none",
    requires_key=True,
    notes="No AI provider is connected yet — use the setup guide or Settings.",
)


def register_provider(provider: Provider) -> None:
    """Add (or replace) a provider entry at runtime.

    The shipped registry above is static. This hook exists for embedders and
    for the test suite, which registers an offline deterministic backend
    without that backend ever appearing in the product.
    """
    PROVIDERS[provider.id] = provider


def get_provider(provider_id: str) -> Provider | None:
    return PROVIDERS.get((provider_id or "").lower())


def provider_ids() -> list[str]:
    return list(PROVIDERS.keys())

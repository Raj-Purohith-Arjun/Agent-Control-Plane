import os
from collections.abc import Mapping

from worker.llm.anthropic_client import AnthropicLLM
from worker.llm.errors import LLMConfigError, MissingAPIKeyError
from worker.llm.gemini_client import DEFAULT_GEMINI_MODEL, GeminiProvider
from worker.llm.openai_client import OpenAILLM
from worker.llm.protocol import LLMClient
from worker.llm.scripted import PerRunScriptedLLM
from worker.llm.scripts import DEFAULT_SCRIPT, get_script

PROVIDERS = ("scripted", "fake", "anthropic", "openai", "ollama", "gemini")
DEFAULT_PROVIDER = "scripted"
DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434/v1"
# Ollama ignores the key, but the OpenAI SDK refuses to start without one.
_OLLAMA_PLACEHOLDER_KEY = "ollama"


def _get(env: Mapping[str, str], name: str) -> str:
    return env.get(name, "").strip()


def _require_key(env: Mapping[str, str], name: str, provider: str) -> str:
    key = _get(env, name)
    if not key:
        raise MissingAPIKeyError(f"{name} is required when LLM_PROVIDER={provider}")
    return key


def get_llm_client(env: Mapping[str, str] | None = None) -> LLMClient:
    """Build the LLM client selected by LLM_PROVIDER (default: scripted)."""
    env = os.environ if env is None else env
    provider = _get(env, "LLM_PROVIDER").lower() or DEFAULT_PROVIDER
    if provider not in PROVIDERS:
        raise LLMConfigError(
            f"LLM_PROVIDER must be one of {', '.join(PROVIDERS)} (got {provider!r})"
        )
    if provider in ("scripted", "fake"):
        return PerRunScriptedLLM(get_script(_get(env, "LLM_SCRIPT") or DEFAULT_SCRIPT))
    if provider == "gemini":
        key = _require_key(env, "GEMINI_API_KEY", provider)
        return GeminiProvider.from_config(
            api_key=key,
            model=_get(env, "LLM_MODEL") or DEFAULT_GEMINI_MODEL,
        )

    model = _get(env, "LLM_MODEL")
    if not model:
        raise LLMConfigError(f"LLM_MODEL is required when LLM_PROVIDER={provider}")

    if provider == "anthropic":
        key = _require_key(env, "ANTHROPIC_API_KEY", provider)
        return AnthropicLLM.from_config(api_key=key, model=model)
    if provider == "openai":
        key = _require_key(env, "OPENAI_API_KEY", provider)
        return OpenAILLM.from_config(api_key=key, model=model)
    return OpenAILLM.from_config(
        api_key=_OLLAMA_PLACEHOLDER_KEY,
        model=model,
        base_url=_get(env, "OLLAMA_BASE_URL") or DEFAULT_OLLAMA_BASE_URL,
        max_tokens_param="max_tokens",
    )

import ast
from pathlib import Path

import pytest
from worker.llm import (
    DEFAULT_GEMINI_MODEL,
    DEFAULT_SCRIPT,
    SDK_MAX_RETRIES,
    SDK_TIMEOUT_S,
    AnthropicLLM,
    ChatMessage,
    GeminiProvider,
    LLMConfigError,
    MissingAPIKeyError,
    OpenAILLM,
    ScriptedLLM,
    factory,
    get_llm_client,
    get_script,
)


def test_fake_provider_alias_returns_scripted_llm() -> None:
    client = get_llm_client({"LLM_PROVIDER": "fake"})
    assert isinstance(client, ScriptedLLM)


def test_anthropic_provider() -> None:
    client = get_llm_client(
        {
            "LLM_PROVIDER": "anthropic",
            "LLM_MODEL": "claude-sonnet-5",
            "ANTHROPIC_API_KEY": "sk",
        }
    )
    assert isinstance(client, AnthropicLLM)
    assert client.model == "claude-sonnet-5"
    assert client.client.api_key == "sk"


def test_openai_provider() -> None:
    client = get_llm_client(
        {"LLM_PROVIDER": "openai", "LLM_MODEL": "gpt-x", "OPENAI_API_KEY": "sk"}
    )
    assert isinstance(client, OpenAILLM)
    assert client.model == "gpt-x"
    assert client.client.api_key == "sk"
    assert client.max_tokens_param == "max_completion_tokens"


def test_provider_name_is_case_and_space_insensitive() -> None:
    client = get_llm_client(
        {"LLM_PROVIDER": " OpenAI ", "LLM_MODEL": "m", "OPENAI_API_KEY": "sk"}
    )
    assert isinstance(client, OpenAILLM)


def test_ollama_uses_openai_client_with_base_url_and_no_key() -> None:
    client = get_llm_client(
        {
            "LLM_PROVIDER": "ollama",
            "LLM_MODEL": "llama3.2",
            "OLLAMA_BASE_URL": "http://ollama:11434/v1",
        }
    )
    assert isinstance(client, OpenAILLM)
    assert client.model == "llama3.2"
    assert str(client.client.base_url).rstrip("/") == "http://ollama:11434/v1"
    assert client.max_tokens_param == "max_tokens"


def test_ollama_default_base_url() -> None:
    client = get_llm_client({"LLM_PROVIDER": "ollama", "LLM_MODEL": "llama3.2"})
    assert isinstance(client, OpenAILLM)
    assert str(client.client.base_url).rstrip("/") == "http://localhost:11434/v1"


@pytest.mark.parametrize(
    ("provider", "key_var"),
    [
        ("anthropic", "ANTHROPIC_API_KEY"),
        ("openai", "OPENAI_API_KEY"),
        ("gemini", "GEMINI_API_KEY"),
    ],
)
@pytest.mark.parametrize("key_value", [None, "", "   "])
def test_missing_api_key_is_clear(
    provider: str, key_var: str, key_value: str | None
) -> None:
    env = {"LLM_PROVIDER": provider, "LLM_MODEL": "m"}
    if key_value is not None:
        env[key_var] = key_value
    with pytest.raises(MissingAPIKeyError) as exc:
        get_llm_client(env)
    assert key_var in str(exc.value)
    assert provider in str(exc.value)


def test_gemini_provider_defaults_to_flash_lite() -> None:
    client = get_llm_client({"LLM_PROVIDER": "gemini", "GEMINI_API_KEY": "gk"})
    assert isinstance(client, GeminiProvider)
    assert client.model == DEFAULT_GEMINI_MODEL
    assert DEFAULT_GEMINI_MODEL == "gemini-2.5-flash-lite"


def test_gemini_provider_accepts_explicit_model() -> None:
    client = get_llm_client(
        {
            "LLM_PROVIDER": "gemini",
            "LLM_MODEL": "gemini-2.5-flash",
            "GEMINI_API_KEY": "gk",
        }
    )
    assert isinstance(client, GeminiProvider)
    assert client.model == "gemini-2.5-flash"


def test_missing_api_key_is_a_config_error() -> None:
    assert issubclass(MissingAPIKeyError, LLMConfigError)


@pytest.mark.parametrize("provider", [None, "", "  ", "scripted", " Scripted "])
async def test_scripted_is_default_and_needs_no_model_or_keys(
    provider: str | None,
) -> None:
    env = {} if provider is None else {"LLM_PROVIDER": provider}
    client = get_llm_client(env)
    assert isinstance(client, ScriptedLLM)
    response = await client.complete(
        [ChatMessage(role="user", content="hi")], max_tokens=16
    )
    assert response == get_script(DEFAULT_SCRIPT)[0]


async def test_scripted_uses_llm_script() -> None:
    client = get_llm_client({"LLM_PROVIDER": "scripted", "LLM_SCRIPT": DEFAULT_SCRIPT})
    assert isinstance(client, ScriptedLLM)
    for expected in get_script(DEFAULT_SCRIPT):
        got = await client.complete(
            [ChatMessage(role="user", content="x")], max_tokens=1
        )
        assert got == expected


def test_scripted_unknown_script_is_config_error() -> None:
    with pytest.raises(LLMConfigError, match="LLM_SCRIPT"):
        get_llm_client({"LLM_SCRIPT": "no_such_script"})


def test_unknown_provider() -> None:
    with pytest.raises(LLMConfigError) as exc:
        get_llm_client({"LLM_PROVIDER": "bedrock", "LLM_MODEL": "m"})
    message = str(exc.value)
    assert "LLM_PROVIDER" in message
    assert "bedrock" in message
    for valid in ("scripted", "anthropic", "openai", "ollama", "gemini"):
        assert valid in message


@pytest.mark.parametrize(
    "env",
    [
        {"LLM_PROVIDER": "anthropic", "LLM_MODEL": "m", "ANTHROPIC_API_KEY": "sk"},
        {"LLM_PROVIDER": "openai", "LLM_MODEL": "m", "OPENAI_API_KEY": "sk"},
        {"LLM_PROVIDER": "ollama", "LLM_MODEL": "m"},
    ],
)
def test_sdk_clients_use_shared_timeout_and_retries(env: dict[str, str]) -> None:
    client = get_llm_client(env)
    assert isinstance(client, AnthropicLLM | OpenAILLM)
    assert SDK_TIMEOUT_S == 60.0
    assert SDK_MAX_RETRIES == 2
    assert client.client.timeout == SDK_TIMEOUT_S
    assert client.client.max_retries == SDK_MAX_RETRIES


def test_factory_does_not_import_provider_sdks() -> None:
    tree = ast.parse(Path(factory.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not imported & {"anthropic", "openai"}


@pytest.mark.parametrize("model", [None, "", "  "])
def test_missing_model(model: str | None) -> None:
    env = {"LLM_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "sk"}
    if model is not None:
        env["LLM_MODEL"] = model
    with pytest.raises(LLMConfigError, match="LLM_MODEL"):
        get_llm_client(env)

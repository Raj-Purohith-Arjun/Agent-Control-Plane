import pytest
from worker.llm import (
    AnthropicLLM,
    LLMConfigError,
    MissingAPIKeyError,
    OpenAILLM,
    get_llm_client,
)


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
    [("anthropic", "ANTHROPIC_API_KEY"), ("openai", "OPENAI_API_KEY")],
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


def test_missing_api_key_is_a_config_error() -> None:
    assert issubclass(MissingAPIKeyError, LLMConfigError)


@pytest.mark.parametrize("provider", [None, "", "gemini"])
def test_unknown_or_unset_provider(provider: str | None) -> None:
    env = {"LLM_MODEL": "m"}
    if provider is not None:
        env["LLM_PROVIDER"] = provider
    with pytest.raises(LLMConfigError) as exc:
        get_llm_client(env)
    message = str(exc.value)
    assert "LLM_PROVIDER" in message
    for valid in ("anthropic", "openai", "ollama"):
        assert valid in message


@pytest.mark.parametrize("model", [None, "", "  "])
def test_missing_model(model: str | None) -> None:
    env = {"LLM_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "sk"}
    if model is not None:
        env["LLM_MODEL"] = model
    with pytest.raises(LLMConfigError, match="LLM_MODEL"):
        get_llm_client(env)

import pytest
from worker.llm import (
    DEFAULT_SCRIPT,
    LLMConfigError,
    StopReason,
    get_script,
    register_script,
    script_names,
)


def test_default_script_is_answer_directly() -> None:
    assert DEFAULT_SCRIPT == "answer_directly"
    assert "answer_directly" in script_names()


def test_answer_directly_is_one_text_response_without_tool_calls() -> None:
    [response] = get_script("answer_directly")
    assert response.text
    assert response.tool_calls == []
    assert response.stop_reason is StopReason.END_TURN


def test_get_script_returns_a_fresh_list_each_time() -> None:
    first = get_script("answer_directly")
    first.clear()
    assert len(get_script("answer_directly")) == 1


def test_scripts_are_deterministic() -> None:
    assert get_script("answer_directly") == get_script("answer_directly")


def test_unknown_script_is_a_clear_config_error() -> None:
    with pytest.raises(LLMConfigError) as exc:
        get_script("nope")
    message = str(exc.value)
    assert "LLM_SCRIPT" in message
    assert "nope" in message
    assert "answer_directly" in message


def test_duplicate_registration_is_rejected() -> None:
    with pytest.raises(ValueError, match="answer_directly"):
        register_script("answer_directly")(list)

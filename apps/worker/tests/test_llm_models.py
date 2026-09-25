from typing import ClassVar

import pytest
from contracts import ToolCall, ToolResult
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from worker.llm import (
    ChatMessage,
    LLMResponse,
    StopReason,
    ToolSpec,
    Usage,
    tool_result_text,
)


class SearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(description="What to look for.")
    limit: int = 5


class SearchOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hits: list[str]


class SearchTool:
    name: ClassVar[str] = "search"
    description: ClassVar[str] = "Search the knowledge base."
    InputModel: ClassVar[type[SearchInput]] = SearchInput
    OutputModel: ClassVar[type[SearchOutput]] = SearchOutput
    side_effecting: ClassVar[bool] = False

    async def run(self, args: SearchInput) -> SearchOutput:
        return SearchOutput(hits=[args.query])


def test_stop_reason_values_are_stable() -> None:
    assert {r.value for r in StopReason} == {
        "end_turn",
        "tool_use",
        "max_tokens",
        "stop_sequence",
        "refusal",
        "other",
    }


def test_usage_total_is_sum_and_defaults_to_zero() -> None:
    assert Usage().total_tokens == 0
    assert Usage(input_tokens=10, output_tokens=5).total_tokens == 15


def test_usage_rejects_negative_tokens() -> None:
    with pytest.raises(ValidationError):
        Usage(input_tokens=-1)


def test_llm_response_defaults_and_forbids_extra() -> None:
    resp = LLMResponse(stop_reason=StopReason.END_TURN, model="m")
    assert resp.text == ""
    assert resp.tool_calls == []
    assert resp.usage == Usage()
    with pytest.raises(ValidationError):
        LLMResponse.model_validate(
            {"stop_reason": "end_turn", "model": "m", "bogus": 1}
        )


def test_tool_spec_from_tool_uses_input_model_schema() -> None:
    spec = ToolSpec.from_tool(SearchTool())
    assert spec.name == "search"
    assert spec.description == "Search the knowledge base."
    assert spec.input_schema == SearchInput.model_json_schema()
    assert spec.input_schema["required"] == ["query"]


def test_tool_spec_rejects_unsafe_name() -> None:
    with pytest.raises(ValidationError):
        ToolSpec(name="bad name!", description="d", input_schema={})


def test_user_and_assistant_messages() -> None:
    call = ToolCall(id="c1", name="search", arguments={"query": "x"})
    assert ChatMessage(role="user", content="hi").content == "hi"
    msg = ChatMessage(role="assistant", content="", tool_calls=[call])
    assert msg.tool_calls == [call]


def test_tool_calls_only_allowed_on_assistant() -> None:
    call = ToolCall(id="c1", name="search")
    with pytest.raises(ValidationError, match="tool_calls"):
        ChatMessage(role="user", content="hi", tool_calls=[call])


def test_tool_message_requires_tool_result() -> None:
    with pytest.raises(ValidationError, match="tool_result"):
        ChatMessage(role="tool", content="x")


def test_tool_result_only_allowed_on_tool_role() -> None:
    result = ToolResult(call_id="c1", ok=True, output={"a": 1})
    with pytest.raises(ValidationError, match="tool_result"):
        ChatMessage(role="user", content="x", tool_result=result)
    assert ChatMessage(role="tool", tool_result=result).tool_result == result


def test_chat_message_forbids_extra_and_unknown_role() -> None:
    with pytest.raises(ValidationError):
        ChatMessage.model_validate({"role": "user", "content": "x", "name": "bob"})
    with pytest.raises(ValidationError):
        ChatMessage.model_validate({"role": "system", "content": "x"})


def test_tool_result_text() -> None:
    ok = ToolResult(call_id="c1", ok=True, output={"hits": ["a"]})
    empty = ToolResult(call_id="c1", ok=True)
    failed = ToolResult(call_id="c1", ok=False, error="boom")
    assert tool_result_text(ok) == '{"hits": ["a"]}'
    assert tool_result_text(empty) == ""
    assert tool_result_text(failed) == "boom"

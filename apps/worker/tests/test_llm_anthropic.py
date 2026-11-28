import json
from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from anthropic import AsyncAnthropic
from anthropic.types import Message
from contracts import ToolCall, ToolResult
from worker.llm import (
    AnthropicLLM,
    ChatMessage,
    LLMClient,
    LLMResponseError,
    StopReason,
    ToolSpec,
    parse_anthropic_response,
    to_anthropic_messages,
    to_anthropic_tools,
)

Loader = Callable[[str], dict[str, Any]]

SPEC = ToolSpec(
    name="search",
    description="Search things.",
    input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
)


def test_to_anthropic_tools() -> None:
    assert to_anthropic_tools([SPEC]) == [
        {
            "name": "search",
            "description": "Search things.",
            "input_schema": SPEC.input_schema,
        }
    ]


def test_to_anthropic_messages_full_turn() -> None:
    calls = [
        ToolCall(id="toolu_1", name="search", arguments={"query": "x"}),
        ToolCall(id="toolu_2", name="echo", arguments={}),
    ]
    messages = [
        ChatMessage(role="user", content="find x"),
        ChatMessage(role="assistant", content="Looking.", tool_calls=calls),
        ChatMessage(
            role="tool",
            tool_result=ToolResult(call_id="toolu_1", ok=True, output={"hits": 1}),
        ),
        ChatMessage(
            role="tool",
            tool_result=ToolResult(call_id="toolu_2", ok=False, error="boom"),
        ),
        ChatMessage(role="user", content="thanks"),
    ]

    assert to_anthropic_messages(messages) == [
        {"role": "user", "content": [{"type": "text", "text": "find x"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Looking."},
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "search",
                    "input": {"query": "x"},
                },
                {"type": "tool_use", "id": "toolu_2", "name": "echo", "input": {}},
            ],
        },
        # Consecutive tool results and the following user text share one user turn,
        # because Anthropic requires strictly alternating roles.
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_1",
                    "content": '{"hits": 1}',
                    "is_error": False,
                },
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_2",
                    "content": "boom",
                    "is_error": True,
                },
                {"type": "text", "text": "thanks"},
            ],
        },
    ]


def test_assistant_without_text_emits_only_tool_use() -> None:
    msg = ChatMessage(
        role="assistant", tool_calls=[ToolCall(id="toolu_1", name="echo", arguments={})]
    )
    assert to_anthropic_messages([msg])[0]["content"] == [
        {"type": "tool_use", "id": "toolu_1", "name": "echo", "input": {}}
    ]


def test_parse_text_response(load_fixture: Loader) -> None:
    resp = parse_anthropic_response(
        Message.model_validate(load_fixture("anthropic_text.json"))
    )
    assert resp.text == "The answer is 42."
    assert resp.tool_calls == []
    assert resp.stop_reason is StopReason.END_TURN
    assert (resp.usage.input_tokens, resp.usage.output_tokens) == (25, 7)
    assert resp.model == "claude-sonnet-5"


def test_parse_tool_use_response(load_fixture: Loader) -> None:
    raw = Message.model_validate(load_fixture("anthropic_tool_use.json"))
    resp = parse_anthropic_response(raw)
    assert resp.text == "Let me look that up."
    assert resp.stop_reason is StopReason.TOOL_USE
    assert resp.tool_calls == [
        ToolCall(
            id="toolu_01A",
            name="search",
            arguments={"query": "redis streams", "limit": 3},
        ),
        ToolCall(id="toolu_01B", name="echo", arguments={"text": "hi"}),
    ]
    assert resp.usage.total_tokens == 165


def test_parse_max_tokens_joins_text_blocks(load_fixture: Loader) -> None:
    raw = Message.model_validate(load_fixture("anthropic_max_tokens.json"))
    resp = parse_anthropic_response(raw)
    assert resp.text == "Once upon a time"
    assert resp.stop_reason is StopReason.MAX_TOKENS


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("end_turn", StopReason.END_TURN),
        ("tool_use", StopReason.TOOL_USE),
        ("max_tokens", StopReason.MAX_TOKENS),
        ("stop_sequence", StopReason.STOP_SEQUENCE),
        ("refusal", StopReason.REFUSAL),
        ("pause_turn", StopReason.OTHER),
        (None, StopReason.OTHER),
    ],
)
def test_stop_reason_mapping(
    load_fixture: Loader, raw: str | None, expected: StopReason
) -> None:
    data = load_fixture("anthropic_text.json") | {"stop_reason": raw}
    assert (
        parse_anthropic_response(Message.model_validate(data)).stop_reason is expected
    )


def test_cached_input_tokens_count_toward_input(load_fixture: Loader) -> None:
    data = load_fixture("anthropic_text.json")
    data["usage"] = {
        "input_tokens": 5,
        "output_tokens": 7,
        "cache_creation_input_tokens": 100,
        "cache_read_input_tokens": 20,
    }
    resp = parse_anthropic_response(Message.model_validate(data))
    assert resp.usage.input_tokens == 125


def test_invalid_tool_name_raises_response_error(load_fixture: Loader) -> None:
    data = load_fixture("anthropic_tool_use.json")
    data["content"][1]["name"] = "not a safe name!"
    with pytest.raises(LLMResponseError):
        parse_anthropic_response(Message.model_validate(data))


async def test_complete_sends_request_and_parses(load_fixture: Loader) -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=load_fixture("anthropic_tool_use.json"))

    sdk = AsyncAnthropic(
        api_key="test-key",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
        max_retries=0,
    )
    llm = AnthropicLLM(sdk, model="claude-sonnet-5")
    assert isinstance(llm, LLMClient)

    resp = await llm.complete(
        [ChatMessage(role="user", content="find redis")],
        [SPEC],
        system="You are terse.",
        max_tokens=256,
    )

    assert len(seen) == 1
    assert seen[0].url.path == "/v1/messages"
    body = json.loads(seen[0].content)
    assert body["model"] == "claude-sonnet-5"
    assert body["max_tokens"] == 256
    assert body["system"] == "You are terse."
    assert body["tools"] == to_anthropic_tools([SPEC])
    assert body["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "find redis"}]}
    ]
    assert resp.stop_reason is StopReason.TOOL_USE
    assert [c.id for c in resp.tool_calls] == ["toolu_01A", "toolu_01B"]


async def test_complete_omits_empty_tools_and_system(load_fixture: Loader) -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        return httpx2.Response(200, json=load_fixture("anthropic_text.json"))

    sdk = AsyncAnthropic(
        api_key="test-key",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
        max_retries=0,
    )
    await AnthropicLLM(sdk, model="m").complete(
        [ChatMessage(role="user", content="hi")], max_tokens=16
    )
    assert "tools" not in bodies[0]
    assert "system" not in bodies[0]

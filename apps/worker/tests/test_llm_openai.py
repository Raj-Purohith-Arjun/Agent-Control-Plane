import json
from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from contracts import ToolCall, ToolResult
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletion
from worker.llm import (
    ChatMessage,
    LLMClient,
    LLMResponseError,
    OpenAILLM,
    StopReason,
    ToolSpec,
    parse_openai_response,
    to_openai_messages,
    to_openai_tools,
)

Loader = Callable[[str], dict[str, Any]]

SPEC = ToolSpec(
    name="search",
    description="Search things.",
    input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
)


def _parse(data: dict[str, Any]) -> Any:
    return parse_openai_response(ChatCompletion.model_validate(data))


def test_to_openai_tools() -> None:
    assert to_openai_tools([SPEC]) == [
        {
            "type": "function",
            "function": {
                "name": "search",
                "description": "Search things.",
                "parameters": SPEC.input_schema,
            },
        }
    ]


def test_to_openai_messages_full_turn() -> None:
    calls = [ToolCall(id="call_1", name="search", arguments={"query": "x"})]
    messages = [
        ChatMessage(role="user", content="find x"),
        ChatMessage(role="assistant", tool_calls=calls),
        ChatMessage(
            role="tool",
            tool_result=ToolResult(call_id="call_1", ok=True, output={"hits": 1}),
        ),
        ChatMessage(
            role="tool",
            tool_result=ToolResult(call_id="call_2", ok=False, error="boom"),
        ),
        ChatMessage(role="assistant", content="Found it."),
    ]

    assert to_openai_messages(messages, system="Be terse.") == [
        {"role": "system", "content": "Be terse."},
        {"role": "user", "content": "find x"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "search", "arguments": '{"query": "x"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": '{"hits": 1}'},
        {"role": "tool", "tool_call_id": "call_2", "content": "error: boom"},
        {"role": "assistant", "content": "Found it."},
    ]


def test_to_openai_messages_without_system() -> None:
    out = to_openai_messages([ChatMessage(role="user", content="hi")], system=None)
    assert out == [{"role": "user", "content": "hi"}]


def test_parse_text_response(load_fixture: Loader) -> None:
    resp = _parse(load_fixture("openai_text.json"))
    assert resp.text == "The answer is 42."
    assert resp.tool_calls == []
    assert resp.stop_reason is StopReason.END_TURN
    assert (resp.usage.input_tokens, resp.usage.output_tokens) == (25, 7)
    assert resp.model == "gpt-test"


def test_parse_tool_calls_decodes_json_arguments(load_fixture: Loader) -> None:
    resp = _parse(load_fixture("openai_tool_calls.json"))
    assert resp.text == ""
    assert resp.stop_reason is StopReason.TOOL_USE
    assert resp.tool_calls == [
        ToolCall(
            id="call_A", name="search", arguments={"query": "redis streams", "limit": 3}
        ),
        ToolCall(id="call_B", name="echo", arguments={"text": "hi"}),
    ]
    assert resp.usage.total_tokens == 165


def test_parse_length(load_fixture: Loader) -> None:
    resp = _parse(load_fixture("openai_length.json"))
    assert resp.stop_reason is StopReason.MAX_TOKENS
    assert resp.text == "Once upon a time"


def test_missing_usage_counts_as_zero(load_fixture: Loader) -> None:
    resp = _parse(load_fixture("openai_no_usage.json"))
    assert resp.usage.total_tokens == 0
    assert resp.text == "hello"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("stop", StopReason.END_TURN),
        ("tool_calls", StopReason.TOOL_USE),
        ("function_call", StopReason.TOOL_USE),
        ("length", StopReason.MAX_TOKENS),
        ("content_filter", StopReason.REFUSAL),
    ],
)
def test_finish_reason_mapping(
    load_fixture: Loader, raw: str, expected: StopReason
) -> None:
    data = load_fixture("openai_text.json")
    data["choices"][0]["finish_reason"] = raw
    assert _parse(data).stop_reason is expected


def test_unknown_finish_reason_maps_to_other(load_fixture: Loader) -> None:
    raw = ChatCompletion.model_validate(load_fixture("openai_text.json"))
    raw.choices[0].finish_reason = "something_new"  # type: ignore[assignment]
    assert parse_openai_response(raw).stop_reason is StopReason.OTHER


@pytest.mark.parametrize("bad_args", ["{not json", "[1, 2]", '"a string"'])
def test_bad_tool_arguments_raise(load_fixture: Loader, bad_args: str) -> None:
    data = load_fixture("openai_tool_calls.json")
    data["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = bad_args
    with pytest.raises(LLMResponseError, match="call_A"):
        _parse(data)


def test_empty_arguments_string_means_no_arguments(load_fixture: Loader) -> None:
    data = load_fixture("openai_tool_calls.json")
    data["choices"][0]["message"]["tool_calls"][1]["function"]["arguments"] = ""
    assert _parse(data).tool_calls[1].arguments == {}


def test_invalid_tool_name_raises(load_fixture: Loader) -> None:
    data = load_fixture("openai_tool_calls.json")
    data["choices"][0]["message"]["tool_calls"][0]["function"]["name"] = "bad name!"
    with pytest.raises(LLMResponseError):
        _parse(data)


def test_no_choices_raises(load_fixture: Loader) -> None:
    data = load_fixture("openai_text.json") | {"choices": []}
    with pytest.raises(LLMResponseError, match="choices"):
        _parse(data)


def _sdk(
    handler: Callable[[httpx2.Request], httpx2.Response], **kw: Any
) -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key="test-key",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
        max_retries=0,
        **kw,
    )


async def test_complete_sends_request_and_parses(load_fixture: Loader) -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=load_fixture("openai_tool_calls.json"))

    llm = OpenAILLM(_sdk(handler), model="gpt-test")
    assert isinstance(llm, LLMClient)

    resp = await llm.complete(
        [ChatMessage(role="user", content="find redis")],
        [SPEC],
        system="Be terse.",
        max_tokens=256,
    )

    assert len(seen) == 1
    assert seen[0].url.path.endswith("/chat/completions")
    body = json.loads(seen[0].content)
    assert body["model"] == "gpt-test"
    assert body["max_completion_tokens"] == 256
    assert "max_tokens" not in body
    assert body["tools"] == to_openai_tools([SPEC])
    assert body["messages"] == [
        {"role": "system", "content": "Be terse."},
        {"role": "user", "content": "find redis"},
    ]
    assert [c.id for c in resp.tool_calls] == ["call_A", "call_B"]


async def test_complete_can_use_legacy_max_tokens_param(load_fixture: Loader) -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        return httpx2.Response(200, json=load_fixture("openai_no_usage.json"))

    llm = OpenAILLM(_sdk(handler), model="llama3.2", max_tokens_param="max_tokens")
    await llm.complete([ChatMessage(role="user", content="hi")], max_tokens=16)
    assert bodies[0]["max_tokens"] == 16
    assert "max_completion_tokens" not in bodies[0]
    assert "tools" not in bodies[0]

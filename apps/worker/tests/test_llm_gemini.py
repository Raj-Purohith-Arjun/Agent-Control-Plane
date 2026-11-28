import json
import os
from typing import Any

import httpx
import pytest
from contracts import ToolCall, ToolResult
from worker.llm import (
    DEFAULT_GEMINI_MODEL,
    SDK_TIMEOUT_S,
    ChatMessage,
    GeminiProvider,
    LLMClient,
    LLMResponse,
    LLMResponseError,
    ScriptedLLM,
    StopReason,
    ToolSpec,
    Usage,
    parse_gemini_response,
    to_gemini_contents,
    to_gemini_tools,
)

SPEC = ToolSpec(
    name="search",
    description="Search things.",
    input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
)


def _mock_gemini(handler: Any, model: str = DEFAULT_GEMINI_MODEL) -> GeminiProvider:
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=SDK_TIMEOUT_S,
    )
    return GeminiProvider(client, api_key="test-gemini-key", model=model)


@pytest.mark.parametrize("kind", ["scripted", "gemini"])
async def test_provider_contract_suite(kind: str) -> None:
    if kind == "scripted":
        provider: LLMClient = ScriptedLLM(
            [
                LLMResponse(
                    text="Calling tool.",
                    tool_calls=[
                        ToolCall(id="c1", name="search", arguments={"query": "x"})
                    ],
                    stop_reason=StopReason.TOOL_USE,
                    usage=Usage(input_tokens=10, output_tokens=4),
                    model="scripted",
                ),
                LLMResponse(
                    text="Done.",
                    stop_reason=StopReason.END_TURN,
                    usage=Usage(input_tokens=12, output_tokens=3),
                    model="scripted",
                ),
            ]
        )
    else:
        responses = [
            {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {"text": "Calling tool."},
                                {
                                    "functionCall": {
                                        "name": "search",
                                        "args": {"query": "x"},
                                    }
                                },
                            ],
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 4},
            },
            {
                "candidates": [
                    {
                        "content": {"role": "model", "parts": [{"text": "Done."}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 3},
            },
        ]
        idx = 0

        def handler(_req: httpx.Request) -> httpx.Response:
            nonlocal idx
            body = responses[idx]
            idx += 1
            return httpx.Response(200, json=body)

        provider = _mock_gemini(handler)

    assert isinstance(provider, LLMClient)
    first = await provider.complete(
        [ChatMessage(role="user", content="find x")],
        [SPEC],
        system="Be concise.",
        max_tokens=128,
    )
    assert first.stop_reason is StopReason.TOOL_USE
    assert len(first.tool_calls) == 1
    assert first.tool_calls[0].name == "search"
    assert first.usage.total_tokens == 14

    second = await provider.complete(
        [
            ChatMessage(role="user", content="find x"),
            ChatMessage(
                role="assistant", content="Calling tool.", tool_calls=first.tool_calls
            ),
            ChatMessage(
                role="tool",
                tool_result=ToolResult(
                    call_id=first.tool_calls[0].id,
                    ok=True,
                    output={"hits": ["x"]},
                ),
            ),
        ],
        [SPEC],
        system="Be concise.",
        max_tokens=128,
    )
    assert second.stop_reason is StopReason.END_TURN
    assert second.text == "Done."
    assert second.usage.total_tokens == 15


def test_to_gemini_tools() -> None:
    assert to_gemini_tools([SPEC]) == [
        {
            "functionDeclarations": [
                {
                    "name": "search",
                    "description": "Search things.",
                    "parameters": SPEC.input_schema,
                }
            ]
        }
    ]


def test_to_gemini_contents_full_turn() -> None:
    calls = [ToolCall(id="c1", name="search", arguments={"query": "x"})]
    messages = [
        ChatMessage(role="user", content="find x"),
        ChatMessage(role="assistant", content="Looking.", tool_calls=calls),
        ChatMessage(
            role="tool",
            tool_result=ToolResult(call_id="c1", ok=True, output={"hits": 1}),
        ),
    ]
    assert to_gemini_contents(messages) == [
        {"role": "user", "parts": [{"text": "find x"}]},
        {
            "role": "model",
            "parts": [
                {"text": "Looking."},
                {"functionCall": {"name": "search", "args": {"query": "x"}}},
            ],
        },
        {
            "role": "user",
            "parts": [
                {
                    "functionResponse": {
                        "name": "search",
                        "response": {"result": '{"hits": 1}'},
                    }
                }
            ],
        },
    ]


@pytest.mark.parametrize(
    ("finish_reason", "expected"),
    [
        ("STOP", StopReason.END_TURN),
        ("MAX_TOKENS", StopReason.MAX_TOKENS),
        ("SAFETY", StopReason.REFUSAL),
        ("RECITATION", StopReason.REFUSAL),
        ("OTHER", StopReason.OTHER),
        (None, StopReason.OTHER),
    ],
)
def test_finish_reason_mapping(finish_reason: str | None, expected: StopReason) -> None:
    raw: dict[str, Any] = {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": "ok"}]},
                "finishReason": finish_reason,
            }
        ],
        "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2},
    }
    resp = parse_gemini_response(raw, model=DEFAULT_GEMINI_MODEL)
    assert resp.stop_reason is expected


async def test_gemini_request_headers_url_and_body() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"role": "model", "parts": [{"text": "42"}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1},
            },
        )

    llm = _mock_gemini(handler)
    resp = await llm.complete(
        [ChatMessage(role="user", content="answer")],
        [SPEC],
        system="Terse.",
        max_tokens=64,
    )

    assert len(seen) == 1
    assert (
        str(seen[0].url)
        == f"https://generativelanguage.googleapis.com/v1beta/models/{DEFAULT_GEMINI_MODEL}:generateContent"
    )
    assert seen[0].headers["x-goog-api-key"] == "test-gemini-key"
    body = json.loads(seen[0].content)
    assert body["systemInstruction"] == {"parts": [{"text": "Terse."}]}
    assert body["generationConfig"] == {"maxOutputTokens": 64}
    assert body["tools"] == to_gemini_tools([SPEC])
    assert resp.text == "42"
    assert resp.model == DEFAULT_GEMINI_MODEL


async def test_gemini_http_error_and_malformed_payload_raise() -> None:
    def err_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"message": "quota exceeded"}})

    with pytest.raises(LLMResponseError, match="429"):
        await _mock_gemini(err_handler).complete(
            [ChatMessage(role="user", content="hi")], max_tokens=16
        )

    with pytest.raises(LLMResponseError, match="candidates"):
        parse_gemini_response({"candidates": []}, model=DEFAULT_GEMINI_MODEL)

    with pytest.raises(LLMResponseError):
        parse_gemini_response(
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"functionCall": {"name": "bad name!", "args": {}}}
                            ]
                        }
                    }
                ]
            },
            model=DEFAULT_GEMINI_MODEL,
        )


@pytest.mark.skipif(not os.getenv("GEMINI_API_KEY"), reason="GEMINI_API_KEY not set")
async def test_gemini_live_smoke() -> None:
    from worker.llm import get_llm_client

    llm = get_llm_client({**os.environ, "LLM_PROVIDER": "gemini"})
    resp = await llm.complete(
        [ChatMessage(role="user", content="Reply with one word: ok")],
        max_tokens=16,
    )
    assert resp.text

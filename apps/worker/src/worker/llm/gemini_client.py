"""Gemini REST provider implementing LLMClient via httpx.AsyncClient."""

from collections.abc import Sequence
from typing import Any, Self

import httpx
from contracts import ToolCall
from pydantic import ValidationError

from worker.llm.errors import LLMResponseError
from worker.llm.models import (
    ChatMessage,
    LLMResponse,
    StopReason,
    ToolSpec,
    Usage,
    tool_result_text,
)
from worker.llm.sdk_settings import SDK_TIMEOUT_S

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash-lite"
_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

_FINISH_REASON_MAP: dict[str, StopReason] = {
    "STOP": StopReason.END_TURN,
    "MAX_TOKENS": StopReason.MAX_TOKENS,
    "SAFETY": StopReason.REFUSAL,
    "RECITATION": StopReason.REFUSAL,
    "BLOCKLIST": StopReason.REFUSAL,
    "PROHIBITED_CONTENT": StopReason.REFUSAL,
}


def to_gemini_tools(tools: Sequence[ToolSpec]) -> list[dict[str, Any]]:
    if not tools:
        return []
    return [
        {
            "functionDeclarations": [
                {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": spec.input_schema,
                }
                for spec in tools
            ]
        }
    ]


def to_gemini_contents(messages: Sequence[ChatMessage]) -> list[dict[str, Any]]:
    contents: list[dict[str, Any]] = []
    call_id_to_name: dict[str, str] = {}
    for msg in messages:
        if msg.role == "user":
            contents.append({"role": "user", "parts": [{"text": msg.content}]})
        elif msg.role == "assistant":
            parts: list[dict[str, Any]] = []
            if msg.content:
                parts.append({"text": msg.content})
            for call in msg.tool_calls:
                call_id_to_name[call.id] = call.name
                parts.append(
                    {
                        "functionCall": {
                            "name": call.name,
                            "args": dict(call.arguments),
                        }
                    }
                )
            contents.append({"role": "model", "parts": parts})
        elif msg.role == "tool" and msg.tool_result is not None:
            tool_name = call_id_to_name.get(
                msg.tool_result.call_id, msg.tool_result.call_id
            )
            contents.append(
                {
                    "role": "user",
                    "parts": [
                        {
                            "functionResponse": {
                                "name": tool_name,
                                "response": {
                                    "result": tool_result_text(msg.tool_result)
                                },
                            }
                        }
                    ],
                }
            )
    return contents


def parse_gemini_response(raw: dict[str, Any], *, model: str) -> LLMResponse:
    candidates = raw.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise LLMResponseError("Gemini response contained no candidates")
    candidate = candidates[0]
    if not isinstance(candidate, dict):
        raise LLMResponseError("Gemini candidate must be an object")

    content = candidate.get("content") or {}
    parts = content.get("parts") or []
    if not isinstance(parts, list):
        raise LLMResponseError("Gemini candidate content.parts must be a list")

    text_chunks: list[str] = []
    tool_calls: list[ToolCall] = []
    for idx, part in enumerate(parts):
        if not isinstance(part, dict):
            continue
        if isinstance(part.get("text"), str):
            text_chunks.append(part["text"])
        if "functionCall" in part:
            fc = part["functionCall"]
            if not isinstance(fc, dict):
                raise LLMResponseError("Gemini functionCall must be an object")
            args = fc.get("args", {})
            if not isinstance(args, dict):
                raise LLMResponseError("Gemini functionCall args must be an object")
            try:
                tool_calls.append(
                    ToolCall(
                        id=f"gemini_call_{idx}",
                        name=fc.get("name", ""),
                        arguments=args,
                    )
                )
            except ValidationError as exc:
                raise LLMResponseError(f"invalid Gemini functionCall: {exc}") from exc

    finish_reason = candidate.get("finishReason")
    if tool_calls and finish_reason in (None, "STOP"):
        stop_reason = StopReason.TOOL_USE
    elif isinstance(finish_reason, str):
        stop_reason = _FINISH_REASON_MAP.get(finish_reason, StopReason.OTHER)
    else:
        stop_reason = StopReason.OTHER

    usage_raw = raw.get("usageMetadata") or {}
    usage = Usage(
        input_tokens=int(usage_raw.get("promptTokenCount", 0) or 0),
        output_tokens=int(usage_raw.get("candidatesTokenCount", 0) or 0),
    )

    return LLMResponse(
        text="".join(text_chunks),
        tool_calls=tool_calls,
        stop_reason=stop_reason,
        usage=usage,
        model=model,
    )


class GeminiProvider:
    """Async Gemini generateContent adapter implementing LLMClient."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        api_key: str,
        model: str = DEFAULT_GEMINI_MODEL,
    ) -> None:
        self.client = client
        self._api_key = api_key
        self.model = model

    @classmethod
    def from_config(cls, *, api_key: str, model: str = DEFAULT_GEMINI_MODEL) -> Self:
        return cls(
            httpx.AsyncClient(timeout=SDK_TIMEOUT_S),
            api_key=api_key,
            model=model,
        )

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec] = (),
        *,
        system: str | None = None,
        max_tokens: int,
    ) -> LLMResponse:
        body: dict[str, Any] = {
            "contents": to_gemini_contents(messages),
            "generationConfig": {"maxOutputTokens": max_tokens},
        }
        if system is not None:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if tools:
            body["tools"] = to_gemini_tools(tools)

        try:
            resp = await self.client.post(
                f"{_BASE_URL}/{self.model}:generateContent",
                headers={"x-goog-api-key": self._api_key},
                json=body,
            )
        except httpx.HTTPError as exc:
            raise LLMResponseError(f"Gemini request failed: {exc}") from exc

        if resp.status_code != 200:
            raise LLMResponseError(
                f"Gemini returned HTTP {resp.status_code}: {resp.text}"
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise LLMResponseError("Gemini returned invalid JSON") from exc

        if not isinstance(data, dict):
            raise LLMResponseError("Gemini response must be a JSON object")

        return parse_gemini_response(data, model=self.model)

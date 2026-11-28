from collections.abc import Sequence
from typing import Any, Self

from anthropic import AsyncAnthropic
from anthropic.types import Message, TextBlock, ToolUseBlock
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
from worker.llm.sdk_settings import SDK_MAX_RETRIES, SDK_TIMEOUT_S

_STOP_REASONS = {
    "end_turn": StopReason.END_TURN,
    "tool_use": StopReason.TOOL_USE,
    "max_tokens": StopReason.MAX_TOKENS,
    "stop_sequence": StopReason.STOP_SEQUENCE,
    "refusal": StopReason.REFUSAL,
}


def to_anthropic_tools(tools: Sequence[ToolSpec]) -> list[dict[str, Any]]:
    return [
        {"name": t.name, "description": t.description, "input_schema": t.input_schema}
        for t in tools
    ]


def _blocks(message: ChatMessage) -> list[dict[str, Any]]:
    if message.tool_result is not None:
        result = message.tool_result
        return [
            {
                "type": "tool_result",
                "tool_use_id": result.call_id,
                "content": tool_result_text(result),
                "is_error": not result.ok,
            }
        ]
    blocks: list[dict[str, Any]] = []
    if message.content:
        blocks.append({"type": "text", "text": message.content})
    blocks.extend(
        {"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments}
        for c in message.tool_calls
    )
    return blocks


def to_anthropic_messages(messages: Sequence[ChatMessage]) -> list[dict[str, Any]]:
    """Convert to Anthropic turns, merging same-role neighbours.

    Anthropic requires alternating user/assistant turns, and tool results are
    sent as user content, so consecutive tool/user messages share one turn.
    """
    out: list[dict[str, Any]] = []
    for message in messages:
        role = "assistant" if message.role == "assistant" else "user"
        blocks = _blocks(message)
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": blocks})
    return out


def parse_anthropic_response(message: Message) -> LLMResponse:
    texts: list[str] = []
    calls: list[ToolCall] = []
    try:
        for block in message.content:
            if isinstance(block, TextBlock):
                texts.append(block.text)
            elif isinstance(block, ToolUseBlock):
                raw = {"id": block.id, "name": block.name, "arguments": block.input}
                calls.append(ToolCall.model_validate(raw))
    except ValidationError as exc:
        raise LLMResponseError(
            f"invalid tool call in Anthropic response: {exc}"
        ) from exc

    usage = message.usage
    input_tokens = (
        usage.input_tokens
        + (usage.cache_creation_input_tokens or 0)
        + (usage.cache_read_input_tokens or 0)
    )
    stop = _STOP_REASONS.get(message.stop_reason or "", StopReason.OTHER)
    return LLMResponse(
        text="".join(texts),
        tool_calls=calls,
        stop_reason=stop,
        usage=Usage(input_tokens=input_tokens, output_tokens=usage.output_tokens),
        model=message.model,
    )


class AnthropicLLM:
    def __init__(self, client: AsyncAnthropic, model: str) -> None:
        self.client = client
        self.model = model

    @classmethod
    def from_config(cls, *, api_key: str, model: str) -> Self:
        client = AsyncAnthropic(
            api_key=api_key, timeout=SDK_TIMEOUT_S, max_retries=SDK_MAX_RETRIES
        )
        return cls(client, model)

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec] = (),
        *,
        system: str | None = None,
        max_tokens: int,
    ) -> LLMResponse:
        params: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "messages": to_anthropic_messages(messages),
        }
        if tools:
            params["tools"] = to_anthropic_tools(tools)
        if system is not None:
            params["system"] = system
        response = await self.client.messages.create(**params)
        return parse_anthropic_response(response)

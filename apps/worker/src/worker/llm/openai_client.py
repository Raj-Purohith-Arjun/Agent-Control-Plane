import json
from collections.abc import Sequence
from typing import Any, Literal, Self

from contracts import ToolCall
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletion, ChatCompletionMessageFunctionToolCall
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

MaxTokensParam = Literal["max_completion_tokens", "max_tokens"]

_FINISH_REASONS = {
    "stop": StopReason.END_TURN,
    "tool_calls": StopReason.TOOL_USE,
    "function_call": StopReason.TOOL_USE,
    "length": StopReason.MAX_TOKENS,
    "content_filter": StopReason.REFUSAL,
}


def to_openai_tools(tools: Sequence[ToolSpec]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": t.input_schema,
            },
        }
        for t in tools
    ]


def _message(message: ChatMessage) -> dict[str, Any]:
    if message.tool_result is not None:
        result = message.tool_result
        text = tool_result_text(result)
        # Chat Completions has no is_error flag, so failures are marked in the text.
        return {
            "role": "tool",
            "tool_call_id": result.call_id,
            "content": text if result.ok else f"error: {text}",
        }
    if message.role == "assistant" and message.tool_calls:
        return {
            "role": "assistant",
            "content": message.content or None,
            "tool_calls": [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
                }
                for c in message.tool_calls
            ],
        }
    return {"role": message.role, "content": message.content}


def to_openai_messages(
    messages: Sequence[ChatMessage], system: str | None
) -> list[dict[str, Any]]:
    out = [{"role": "system", "content": system}] if system is not None else []
    out.extend(_message(m) for m in messages)
    return out


def _tool_call(raw: object) -> ToolCall:
    if not isinstance(raw, ChatCompletionMessageFunctionToolCall):
        raise LLMResponseError(f"unsupported tool call type: {type(raw).__name__}")
    try:
        arguments = json.loads(raw.function.arguments) if raw.function.arguments else {}
    except json.JSONDecodeError as exc:
        raise LLMResponseError(
            f"tool call {raw.id} has invalid JSON arguments"
        ) from exc
    if not isinstance(arguments, dict):
        raise LLMResponseError(f"tool call {raw.id} arguments must be a JSON object")
    try:
        return ToolCall(id=raw.id, name=raw.function.name, arguments=arguments)
    except ValidationError as exc:
        raise LLMResponseError(f"invalid tool call {raw.id}: {exc}") from exc


def parse_openai_response(completion: ChatCompletion) -> LLMResponse:
    if not completion.choices:
        raise LLMResponseError("OpenAI response has no choices")
    choice = completion.choices[0]
    usage = completion.usage
    return LLMResponse(
        text=choice.message.content or "",
        tool_calls=[_tool_call(tc) for tc in choice.message.tool_calls or []],
        stop_reason=_FINISH_REASONS.get(choice.finish_reason, StopReason.OTHER),
        usage=Usage(
            input_tokens=usage.prompt_tokens if usage else 0,
            output_tokens=usage.completion_tokens if usage else 0,
        ),
        model=completion.model,
    )


class OpenAILLM:
    """Chat Completions adapter; also serves OpenAI-compatible servers like Ollama."""

    def __init__(
        self,
        client: AsyncOpenAI,
        model: str,
        max_tokens_param: MaxTokensParam = "max_completion_tokens",
    ) -> None:
        self.client = client
        self.model = model
        self.max_tokens_param = max_tokens_param

    @classmethod
    def from_config(
        cls,
        *,
        api_key: str,
        model: str,
        base_url: str | None = None,
        max_tokens_param: MaxTokensParam = "max_completion_tokens",
    ) -> Self:
        client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=SDK_TIMEOUT_S,
            max_retries=SDK_MAX_RETRIES,
        )
        return cls(client, model, max_tokens_param)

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
            "messages": to_openai_messages(messages, system),
            self.max_tokens_param: max_tokens,
        }
        if tools:
            params["tools"] = to_openai_tools(tools)
        response = await self.client.chat.completions.create(**params)
        return parse_openai_response(response)

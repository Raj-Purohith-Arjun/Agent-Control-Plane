import json
from enum import StrEnum
from typing import Any, Literal, Self

from contracts import Tool, ToolCall, ToolResult
from contracts._types import ContractModel, SafeId
from pydantic import Field, JsonValue, NonNegativeInt, computed_field, model_validator


class StopReason(StrEnum):
    END_TURN = "end_turn"
    TOOL_USE = "tool_use"
    MAX_TOKENS = "max_tokens"
    STOP_SEQUENCE = "stop_sequence"
    REFUSAL = "refusal"
    OTHER = "other"


class Usage(ContractModel):
    input_tokens: NonNegativeInt = 0
    output_tokens: NonNegativeInt = 0

    @computed_field  # type: ignore[prop-decorator]
    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class LLMResponse(ContractModel):
    text: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    stop_reason: StopReason
    usage: Usage = Field(default_factory=Usage)
    model: str


class ToolSpec(ContractModel):
    name: SafeId
    description: str
    input_schema: dict[str, JsonValue]

    @classmethod
    def from_tool(cls, tool: Tool[Any, Any]) -> Self:
        return cls(
            name=tool.name,
            description=tool.description,
            input_schema=tool.InputModel.model_json_schema(),
        )


class ChatMessage(ContractModel):
    role: Literal["user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_result: ToolResult | None = None

    @model_validator(mode="after")
    def _fields_match_role(self) -> Self:
        if self.tool_calls and self.role != "assistant":
            raise ValueError("tool_calls are only allowed on assistant messages")
        if self.role == "tool" and self.tool_result is None:
            raise ValueError("tool_result is required on tool messages")
        if self.role != "tool" and self.tool_result is not None:
            raise ValueError("tool_result is only allowed on tool messages")
        return self


def tool_result_text(result: ToolResult) -> str:
    """Render a tool result as the text body sent back to the model."""
    if not result.ok:
        return result.error or ""
    if result.output is None:
        return ""
    return json.dumps(result.output)

"""One payload shape per event type, matching what the API and worker emit."""

import json
from typing import Literal

from pydantic import Field, JsonValue, NonNegativeInt, field_validator

from contracts._types import ContractModel, SafeId
from contracts.enums import EventType, HaltReason, StopReason
from contracts.tools import ToolCall


class EmptyPayload(ContractModel):
    pass


class RunStartedPayload(ContractModel):
    prompt: str


class StepPayload(ContractModel):
    step: NonNegativeInt


class LLMResponsePayload(ContractModel):
    step: NonNegativeInt
    model: str
    text: str
    stop_reason: StopReason
    tokens: NonNegativeInt
    input_tokens: NonNegativeInt
    output_tokens: NonNegativeInt
    tool_calls: list[ToolCall]


class ToolCallPayload(ContractModel):
    call_id: str = Field(min_length=1, max_length=128)
    name: SafeId
    arguments: dict[str, JsonValue]
    side_effecting: bool


class ToolResultPayload(ContractModel):
    call_id: str = Field(min_length=1, max_length=128)
    name: SafeId
    ok: bool  # not Literal[True], which also accepts 1
    side_effecting: bool
    output: dict[str, JsonValue] | None
    error: None

    @field_validator("ok")
    @classmethod
    def _must_succeed(cls, value: bool) -> bool:
        if not value:
            raise ValueError("tool.result requires ok=true")
        return value


class ToolErrorPayload(ContractModel):
    call_id: str = Field(min_length=1, max_length=128)
    name: SafeId
    ok: bool
    side_effecting: bool
    output: None
    error: str = Field(min_length=1)

    @field_validator("ok")
    @classmethod
    def _must_fail(cls, value: bool) -> bool:
        if value:
            raise ValueError("tool.error requires ok=false")
        return value


class HaltPayload(ContractModel):
    halt_reason: HaltReason


class RunCancelledPayload(ContractModel):
    halt_reason: Literal[HaltReason.CANCELLED]


PAYLOAD_MODELS: dict[EventType, type[ContractModel]] = {
    "run.queued": EmptyPayload,
    "run.started": RunStartedPayload,
    "step.started": StepPayload,
    "llm.request": StepPayload,
    "llm.response": LLMResponsePayload,
    "tool.call": ToolCallPayload,
    "tool.result": ToolResultPayload,
    "tool.error": ToolErrorPayload,
    "checkpoint.saved": StepPayload,
    "run.halted": HaltPayload,
    "run.completed": EmptyPayload,
    "run.failed": HaltPayload,
    "run.cancelled": RunCancelledPayload,
}


def validate_event_payload(
    event_type: EventType, payload: dict[str, JsonValue]
) -> None:
    """Raise pydantic.ValidationError if payload does not fit its event type."""
    # Strict JSON mode: no "5" -> 5 coercion, but enum values still parse.
    PAYLOAD_MODELS[event_type].model_validate_json(json.dumps(payload), strict=True)

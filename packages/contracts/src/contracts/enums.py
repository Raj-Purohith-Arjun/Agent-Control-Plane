from enum import StrEnum
from typing import Literal


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    HALTED = "halted"
    CANCELLED = "cancelled"


class HaltReason(StrEnum):
    MAX_STEPS = "max_steps"
    MAX_WALL_CLOCK = "max_wall_clock"
    MAX_TOKENS = "max_tokens"
    LOOP_DETECTED = "loop_detected"
    CANCELLED = "cancelled"
    ERROR = "error"


class StopReason(StrEnum):
    END_TURN = "end_turn"
    TOOL_USE = "tool_use"
    MAX_TOKENS = "max_tokens"
    STOP_SEQUENCE = "stop_sequence"
    REFUSAL = "refusal"
    OTHER = "other"


EventType = Literal[
    "run.queued",
    "run.started",
    "step.started",
    "llm.request",
    "llm.response",
    "tool.call",
    "tool.result",
    "tool.error",
    "checkpoint.saved",
    "run.halted",
    "run.completed",
    "run.failed",
    "run.cancelled",
]

TERMINAL_EVENT_TYPES: frozenset[EventType] = frozenset(
    {"run.halted", "run.completed", "run.failed", "run.cancelled"}
)

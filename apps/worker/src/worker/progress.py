"""What a run carries from step to step, and when its budgets run out."""

from dataclasses import dataclass, field

from contracts import HaltReason, RunConfig, RunState, ToolCall

from worker.checkpoint import CheckpointData, PendingStep
from worker.llm import ChatMessage
from worker.tool_runner import canonical_call_signature


@dataclass
class RunProgress:
    """A run's conversation and loop-detection window, as held by one worker."""

    messages: list[ChatMessage]
    started_at: float
    recent_calls: list[str] = field(default_factory=list)
    pending: PendingStep | None = None

    @classmethod
    def begin(cls, prompt: str, started_at: float) -> "RunProgress":
        return cls([ChatMessage(role="user", content=prompt)], started_at)

    @classmethod
    def resume(cls, checkpoint: CheckpointData, started_at: float) -> "RunProgress":
        """Continue from a checkpoint, counting the time already spent."""
        return cls(
            messages=list(checkpoint.messages),
            started_at=started_at - checkpoint.elapsed_s,
            recent_calls=list(checkpoint.recent_calls),
            pending=checkpoint.pending,
        )

    @property
    def has_final_answer(self) -> bool:
        return self.pending is None and self.messages[-1].role == "assistant"

    def is_looping(self, call: ToolCall, config: RunConfig) -> bool:
        """Record a tool call and report whether it has been repeated too often."""
        sig = canonical_call_signature(call)
        self.recent_calls.append(sig)
        if len(self.recent_calls) > config.loop_window:
            self.recent_calls = self.recent_calls[-config.loop_window :]
        return self.recent_calls.count(sig) >= config.loop_repeat_threshold


def exhausted_budget(state: RunState, elapsed_s: float) -> HaltReason | None:
    """Return the budget that stops the run before its next step, if any."""
    if elapsed_s >= state.config.max_wall_clock_s:
        return HaltReason.MAX_WALL_CLOCK
    if state.step >= state.config.max_steps:
        return HaltReason.MAX_STEPS
    if state.tokens_used >= state.config.max_tokens:
        return HaltReason.MAX_TOKENS
    return None

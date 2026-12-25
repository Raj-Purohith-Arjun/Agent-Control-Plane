from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from worker.llm.errors import ScriptExhaustedError
from worker.llm.models import ChatMessage, LLMResponse, ToolSpec


@dataclass(frozen=True)
class RecordedCall:
    messages: tuple[ChatMessage, ...]
    tools: tuple[ToolSpec, ...]
    system: str | None
    max_tokens: int


class ScriptedLLM:
    """Deterministic LLMClient that replays canned responses in order."""

    def __init__(self, responses: Iterable[LLMResponse]) -> None:
        self._queue = deque(responses)
        self.calls: list[RecordedCall] = []

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec] = (),
        *,
        system: str | None = None,
        max_tokens: int,
    ) -> LLMResponse:
        self.calls.append(
            RecordedCall(tuple(messages), tuple(tools), system, max_tokens)
        )
        if not self._queue:
            raise ScriptExhaustedError(
                f"no scripted response left for call #{len(self.calls)}"
            )
        return self._queue.popleft()


class PerRunScriptedLLM(ScriptedLLM):
    """Gives every run the whole script, however many runs share this client.

    The next response is chosen by how many the conversation already holds, so
    no state carries over between runs and a resumed run continues its script.
    Calls are not recorded, because a worker keeps this client for its lifetime.
    """

    def __init__(self, responses: Iterable[LLMResponse]) -> None:
        super().__init__(())
        self._script = tuple(responses)

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec] = (),
        *,
        system: str | None = None,
        max_tokens: int,
    ) -> LLMResponse:
        position = sum(message.role == "assistant" for message in messages)
        if position >= len(self._script):
            raise ScriptExhaustedError(
                f"no scripted response left for turn #{position + 1}"
            )
        return self._script[position].model_copy(deep=True)

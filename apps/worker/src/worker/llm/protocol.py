from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from worker.llm.models import ChatMessage, LLMResponse, ToolSpec


@runtime_checkable
class LLMClient(Protocol):
    async def complete(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec] = (),
        *,
        system: str | None = None,
        max_tokens: int,
    ) -> LLMResponse: ...

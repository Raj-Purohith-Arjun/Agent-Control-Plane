import pytest
from contracts import ToolCall
from worker.llm import (
    ChatMessage,
    LLMClient,
    LLMResponse,
    ScriptedLLM,
    ScriptExhaustedError,
    StopReason,
    ToolSpec,
    Usage,
)


def _resp(text: str) -> LLMResponse:
    return LLMResponse(
        text=text,
        stop_reason=StopReason.END_TURN,
        usage=Usage(input_tokens=1, output_tokens=1),
        model="scripted",
    )


def test_scripted_llm_satisfies_protocol() -> None:
    assert isinstance(ScriptedLLM([]), LLMClient)


async def test_returns_responses_in_order() -> None:
    tool_turn = LLMResponse(
        tool_calls=[ToolCall(id="c1", name="echo", arguments={"text": "hi"})],
        stop_reason=StopReason.TOOL_USE,
        model="scripted",
    )
    llm = ScriptedLLM([tool_turn, _resp("done")])
    msgs = [ChatMessage(role="user", content="go")]
    assert await llm.complete(msgs, max_tokens=10) == tool_turn
    assert (await llm.complete(msgs, max_tokens=10)).text == "done"


async def test_records_every_call() -> None:
    llm = ScriptedLLM([_resp("a"), _resp("b")])
    spec = ToolSpec(name="echo", description="d", input_schema={"type": "object"})
    msgs = [ChatMessage(role="user", content="hi")]

    await llm.complete(msgs, [spec], system="be brief", max_tokens=64)
    await llm.complete(msgs, max_tokens=32)

    assert len(llm.calls) == 2
    first, second = llm.calls
    assert first.messages == tuple(msgs)
    assert first.tools == (spec,)
    assert first.system == "be brief"
    assert first.max_tokens == 64
    assert second.tools == ()
    assert second.system is None
    assert second.max_tokens == 32


async def test_recorded_messages_are_snapshots() -> None:
    llm = ScriptedLLM([_resp("a")])
    msgs = [ChatMessage(role="user", content="hi")]
    await llm.complete(msgs, max_tokens=10)
    msgs.append(ChatMessage(role="user", content="later"))
    assert len(llm.calls[0].messages) == 1


async def test_raises_when_script_exhausted() -> None:
    llm = ScriptedLLM([_resp("only")])
    msgs = [ChatMessage(role="user", content="hi")]
    await llm.complete(msgs, max_tokens=10)
    with pytest.raises(ScriptExhaustedError):
        await llm.complete(msgs, max_tokens=10)
    assert len(llm.calls) == 2

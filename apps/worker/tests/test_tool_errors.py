"""A failing tool must produce tool.error, even with an empty exception message."""

from typing import ClassVar

import fakeredis.aioredis
import pytest
from contracts import RunState, RunStatus, ToolCall, keys, validate_event_payload
from pydantic import BaseModel, ConfigDict
from worker.events import WorkerEventStore
from worker.llm import LLMResponse, ScriptedLLM, StopReason, Usage
from worker.loop import AgentRunner


class EmptyModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RaisingTool:
    name: ClassVar[str] = "boom"
    description: ClassVar[str] = "Always raises."
    InputModel: ClassVar[type[EmptyModel]] = EmptyModel
    OutputModel: ClassVar[type[EmptyModel]] = EmptyModel
    side_effecting: ClassVar[bool] = False

    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def run(self, args: EmptyModel) -> EmptyModel:
        raise self.exc


@pytest.mark.parametrize(
    ("exc", "expected_error"),
    [
        (RuntimeError(), "RuntimeError"),
        (TimeoutError(""), "TimeoutError"),
        (ValueError("bad input"), "bad input"),
    ],
)
async def test_raising_tool_emits_tool_error_and_run_continues(
    exc: Exception, expected_error: str
) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    state = RunState(run_id="run_1", org_id="org_1", tenant_id="acme")
    await redis.hset(  # type: ignore[misc]
        keys.run_key("org_1", "acme", "run_1"),
        mapping={"state": state.model_dump_json(), "version": "0"},
    )
    llm = ScriptedLLM(
        [
            LLMResponse(
                model="scripted",
                tool_calls=[ToolCall(id="c1", name="boom")],
                stop_reason=StopReason.TOOL_USE,
                usage=Usage(input_tokens=1, output_tokens=1),
            ),
            LLMResponse(
                model="scripted",
                text="done",
                stop_reason=StopReason.END_TURN,
                usage=Usage(input_tokens=1, output_tokens=1),
            ),
        ]
    )
    try:
        runner = AgentRunner(redis, llm=llm, tools=[RaisingTool(exc)])  # type: ignore[list-item]
        final = await runner.run("org_1", "acme", "run_1", worker_id="w1", prompt="go")
        events = await WorkerEventStore(redis).list_events("org_1", "acme", "run_1")
    finally:
        await redis.aclose()

    assert final.status is RunStatus.SUCCEEDED
    errors = [e for e in events if e.type == "tool.error"]
    assert [e.payload["error"] for e in errors] == [expected_error]
    # Everything the live loop emits must satisfy the payload contracts.
    for event in events:
        validate_event_payload(event.type, event.payload)

from collections.abc import AsyncGenerator, Sequence
from typing import ClassVar

import fakeredis.aioredis
import pytest
from contracts import HaltReason, RunConfig, RunState, RunStatus, ToolCall, keys
from pydantic import BaseModel, ConfigDict
from worker.events import WorkerEventStore
from worker.lease import LeaseManager
from worker.llm import (
    ChatMessage,
    LLMConfigError,
    LLMResponse,
    ScriptedLLM,
    StopReason,
    ToolSpec,
    Usage,
)
from worker.loop import AgentRunner


class AddInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    a: int
    b: int


class AddOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    total: int


class AddTool:
    name: ClassVar[str] = "add"
    description: ClassVar[str] = "Add two integers."
    InputModel: ClassVar[type[AddInput]] = AddInput
    OutputModel: ClassVar[type[AddOutput]] = AddOutput
    side_effecting: ClassVar[bool] = False

    async def run(self, args: AddInput) -> AddOutput:
        return AddOutput(total=args.a + args.b)


class SideEffectInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str


class SideEffectOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    written: str


class SideEffectTool:
    name: ClassVar[str] = "record"
    description: ClassVar[str] = "Record a value with a side effect."
    InputModel: ClassVar[type[SideEffectInput]] = SideEffectInput
    OutputModel: ClassVar[type[SideEffectOutput]] = SideEffectOutput
    side_effecting: ClassVar[bool] = True

    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def run(self, args: SideEffectInput) -> SideEffectOutput:
        self.log.append(args.value)
        return SideEffectOutput(written=args.value)


class FailingLLM:
    async def complete(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec] = (),
        *,
        system: str | None = None,
        max_tokens: int,
    ) -> LLMResponse:
        raise LLMConfigError("upstream failure")


class SimulatedKillError(BaseException):
    """Simulates a hard mid-run worker termination (SIGKILL)."""


class KillOnSecondCallLLM:
    def __init__(self, first: LLMResponse) -> None:
        self._first = first
        self._calls = 0

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec] = (),
        *,
        system: str | None = None,
        max_tokens: int,
    ) -> LLMResponse:
        self._calls += 1
        if self._calls == 1:
            return self._first
        raise SimulatedKillError("simulated SIGKILL")


@pytest.fixture
async def fake_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        yield redis
    finally:
        await redis.aclose()


async def _seed_run(
    redis: fakeredis.aioredis.FakeRedis,
    tenant_id: str = "acme",
    run_id: str = "run_1",
    config: RunConfig | None = None,
) -> RunState:
    state = RunState(
        run_id=run_id,
        org_id="org_1",
        tenant_id=tenant_id,
        config=config or RunConfig(),
    )
    await redis.hset(  # type: ignore[misc]
        keys.run_key("org_1", tenant_id, run_id),
        mapping={"state": state.model_dump_json(), "version": str(state.version)},
    )
    await WorkerEventStore(redis).append_event("org_1", tenant_id, run_id, "run.queued")  # type: ignore[arg-type]
    return state


async def test_happy_path_emits_expected_events_in_order(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    await _seed_run(fake_redis)
    llm = ScriptedLLM(
        [
            LLMResponse(
                tool_calls=[
                    ToolCall(id="c1", name="add", arguments={"a": 2, "b": 3}),
                    ToolCall(id="c2", name="add", arguments={"a": 1, "bogus": 9}),
                ],
                stop_reason=StopReason.TOOL_USE,
                usage=Usage(input_tokens=10, output_tokens=5),
                model="scripted",
            ),
            LLMResponse(
                text="Result is 5.",
                stop_reason=StopReason.END_TURN,
                usage=Usage(input_tokens=20, output_tokens=4),
                model="scripted",
            ),
        ]
    )
    runner = AgentRunner(fake_redis, llm=llm, tools=[AddTool()])  # type: ignore[arg-type]
    final = await runner.run(
        "org_1", "acme", "run_1", worker_id="w1", prompt="add 2 and 3"
    )

    assert final.status is RunStatus.SUCCEEDED
    assert final.halt_reason is None
    assert final.tokens_used == 39

    events = await WorkerEventStore(fake_redis).list_events("org_1", "acme", "run_1")  # type: ignore[arg-type]
    types = [e.type for e in events]
    assert types == [
        "run.queued",
        "run.started",
        "step.started",
        "llm.request",
        "llm.response",
        "tool.call",
        "tool.result",
        "tool.call",
        "tool.error",
        "checkpoint.saved",
        "step.started",
        "llm.request",
        "llm.response",
        "checkpoint.saved",
        "run.completed",
    ]


async def test_halt_max_steps(fake_redis: fakeredis.aioredis.FakeRedis) -> None:
    await _seed_run(fake_redis, config=RunConfig(max_steps=1))
    llm = ScriptedLLM(
        [
            LLMResponse(
                tool_calls=[ToolCall(id="c1", name="add", arguments={"a": 1, "b": 2})],
                stop_reason=StopReason.TOOL_USE,
                usage=Usage(input_tokens=5, output_tokens=5),
                model="scripted",
            )
        ]
    )
    runner = AgentRunner(fake_redis, llm=llm, tools=[AddTool()])  # type: ignore[arg-type]
    final = await runner.run("org_1", "acme", "run_1", worker_id="w1", prompt="loop")

    assert final.status is RunStatus.HALTED
    assert final.halt_reason is HaltReason.MAX_STEPS
    events = await WorkerEventStore(fake_redis).list_events("org_1", "acme", "run_1")  # type: ignore[arg-type]
    assert events[-1].type == "run.halted"
    assert events[-1].payload["halt_reason"] == "max_steps"


async def test_halt_max_wall_clock(fake_redis: fakeredis.aioredis.FakeRedis) -> None:
    await _seed_run(fake_redis, config=RunConfig(max_wall_clock_s=10))
    ticks = iter([100.0, 100.0, 115.0])
    llm = ScriptedLLM(
        [
            LLMResponse(
                tool_calls=[ToolCall(id="c1", name="add", arguments={"a": 1, "b": 1})],
                stop_reason=StopReason.TOOL_USE,
                usage=Usage(input_tokens=5, output_tokens=5),
                model="scripted",
            )
        ]
    )
    runner = AgentRunner(
        fake_redis,  # type: ignore[arg-type]
        llm=llm,
        tools=[AddTool()],
        clock=lambda: next(ticks, 115.0),
    )
    final = await runner.run("org_1", "acme", "run_1", worker_id="w1", prompt="go")

    assert final.status is RunStatus.HALTED
    assert final.halt_reason is HaltReason.MAX_WALL_CLOCK
    events = await WorkerEventStore(fake_redis).list_events("org_1", "acme", "run_1")  # type: ignore[arg-type]
    assert events[-1].type == "run.halted"
    assert events[-1].payload["halt_reason"] == "max_wall_clock"


async def test_halt_max_tokens(fake_redis: fakeredis.aioredis.FakeRedis) -> None:
    await _seed_run(fake_redis, config=RunConfig(max_tokens=15))
    llm = ScriptedLLM(
        [
            LLMResponse(
                tool_calls=[ToolCall(id="c1", name="add", arguments={"a": 1, "b": 1})],
                stop_reason=StopReason.TOOL_USE,
                usage=Usage(input_tokens=10, output_tokens=6),
                model="scripted",
            )
        ]
    )
    runner = AgentRunner(fake_redis, llm=llm, tools=[AddTool()])  # type: ignore[arg-type]
    final = await runner.run("org_1", "acme", "run_1", worker_id="w1", prompt="go")

    assert final.status is RunStatus.HALTED
    assert final.halt_reason is HaltReason.MAX_TOKENS
    events = await WorkerEventStore(fake_redis).list_events("org_1", "acme", "run_1")  # type: ignore[arg-type]
    assert events[-1].type == "run.halted"
    assert events[-1].payload["halt_reason"] == "max_tokens"


async def test_halt_loop_detected(fake_redis: fakeredis.aioredis.FakeRedis) -> None:
    await _seed_run(
        fake_redis,
        config=RunConfig(max_steps=10, loop_window=4, loop_repeat_threshold=3),
    )
    repeated = LLMResponse(
        tool_calls=[ToolCall(id="c1", name="add", arguments={"a": 1, "b": 1})],
        stop_reason=StopReason.TOOL_USE,
        usage=Usage(input_tokens=2, output_tokens=2),
        model="scripted",
    )
    llm = ScriptedLLM([repeated, repeated, repeated])
    runner = AgentRunner(fake_redis, llm=llm, tools=[AddTool()])  # type: ignore[arg-type]
    final = await runner.run("org_1", "acme", "run_1", worker_id="w1", prompt="repeat")

    assert final.status is RunStatus.HALTED
    assert final.halt_reason is HaltReason.LOOP_DETECTED
    events = await WorkerEventStore(fake_redis).list_events("org_1", "acme", "run_1")  # type: ignore[arg-type]
    assert events[-1].type == "run.halted"
    assert events[-1].payload["halt_reason"] == "loop_detected"


async def test_halt_cancelled(fake_redis: fakeredis.aioredis.FakeRedis) -> None:
    state = await _seed_run(fake_redis)
    cancelled_state = state.model_copy(
        update={
            "status": RunStatus.CANCELLED,
            "halt_reason": HaltReason.CANCELLED,
            "version": 1,
        }
    )
    await fake_redis.hset(  # type: ignore[misc]
        keys.run_key("org_1", "acme", "run_1"),
        mapping={"state": cancelled_state.model_dump_json(), "version": "1"},
    )
    llm = ScriptedLLM(
        [LLMResponse(text="never", stop_reason=StopReason.END_TURN, model="scripted")]
    )
    runner = AgentRunner(fake_redis, llm=llm, tools=[AddTool()])  # type: ignore[arg-type]
    final = await runner.run("org_1", "acme", "run_1", worker_id="w1", prompt="go")

    assert final.status is RunStatus.CANCELLED
    assert final.halt_reason is HaltReason.CANCELLED
    assert llm.calls == []
    events = await WorkerEventStore(fake_redis).list_events("org_1", "acme", "run_1")  # type: ignore[arg-type]
    assert events[-1].type == "run.cancelled"
    assert events[-1].payload["halt_reason"] == "cancelled"


async def test_halt_error_on_llm_failure(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    await _seed_run(fake_redis)
    runner = AgentRunner(fake_redis, llm=FailingLLM(), tools=[AddTool()])  # type: ignore[arg-type]
    final = await runner.run("org_1", "acme", "run_1", worker_id="w1", prompt="go")

    assert final.status is RunStatus.FAILED
    assert final.halt_reason is HaltReason.ERROR
    events = await WorkerEventStore(fake_redis).list_events("org_1", "acme", "run_1")  # type: ignore[arg-type]
    assert events[-1].type == "run.failed"
    assert events[-1].payload["halt_reason"] == "error"


async def test_crash_resume_does_not_repeat_side_effect(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    await _seed_run(fake_redis)
    side_effects: list[str] = []
    tool = SideEffectTool(side_effects)

    step1_resp = LLMResponse(
        tool_calls=[
            ToolCall(id="c1", name="record", arguments={"value": "charge_once"})
        ],
        stop_reason=StopReason.TOOL_USE,
        usage=Usage(input_tokens=5, output_tokens=5),
        model="scripted",
    )
    worker1_llm = KillOnSecondCallLLM(step1_resp)
    runner1 = AgentRunner(fake_redis, llm=worker1_llm, tools=[tool])  # type: ignore[arg-type]

    with pytest.raises(SimulatedKillError, match="simulated SIGKILL"):
        await runner1.run(
            "org_1", "acme", "run_1", worker_id="w1", lease_ttl_ms=30, prompt="charge"
        )

    assert side_effects == ["charge_once"]
    # Simulate lease expiry after Worker 1 died
    await fake_redis.delete(keys.lease_key("org_1", "acme", "run_1"))

    worker2_llm = ScriptedLLM(
        [
            LLMResponse(
                text="Completed after resume.",
                stop_reason=StopReason.END_TURN,
                usage=Usage(input_tokens=8, output_tokens=4),
                model="scripted",
            )
        ]
    )
    runner2 = AgentRunner(fake_redis, llm=worker2_llm, tools=[tool])  # type: ignore[arg-type]
    final = await runner2.run("org_1", "acme", "run_1", worker_id="w2", prompt="charge")

    assert final.status is RunStatus.SUCCEEDED
    assert side_effects == ["charge_once"]
    lease_fence = await fake_redis.get(keys.fence_key("org_1", "acme", "run_1"))
    assert int(lease_fence or "0") == 2
    assert await LeaseManager(fake_redis).get_run("org_1", "acme", "run_1") == final  # type: ignore[arg-type]


async def test_crash_before_checkpoint_save_does_not_repeat_side_effect(
    fake_redis: fakeredis.aioredis.FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_run(fake_redis)
    side_effects: list[str] = []
    tool = SideEffectTool(side_effects)

    step1_resp = LLMResponse(
        tool_calls=[
            ToolCall(id="c1", name="record", arguments={"value": "charge_once"})
        ],
        stop_reason=StopReason.TOOL_USE,
        usage=Usage(input_tokens=5, output_tokens=5),
        model="scripted",
    )
    runner1 = AgentRunner(
        fake_redis,  # type: ignore[arg-type]
        llm=ScriptedLLM([step1_resp]),
        tools=[tool],
    )

    async def fail_checkpoint(*_args: object, **_kwargs: object) -> None:
        raise SimulatedKillError("simulated SIGKILL before checkpoint save")

    monkeypatch.setattr(runner1.checkpoints, "save", fail_checkpoint)

    with pytest.raises(SimulatedKillError, match="before checkpoint save"):
        await runner1.run(
            "org_1", "acme", "run_1", worker_id="w1", lease_ttl_ms=30, prompt="charge"
        )

    assert side_effects == ["charge_once"]
    await fake_redis.delete(keys.lease_key("org_1", "acme", "run_1"))

    # Worker 2 redoes step 1 (its checkpoint was never saved) from the recorded model
    # answer, without asking the model again, and hits the idempotency record.
    runner2 = AgentRunner(
        fake_redis,  # type: ignore[arg-type]
        llm=ScriptedLLM(
            [
                LLMResponse(
                    text="Completed after step-1 replay.",
                    stop_reason=StopReason.END_TURN,
                    usage=Usage(input_tokens=8, output_tokens=4),
                    model="scripted",
                ),
            ]
        ),
        tools=[tool],
    )
    final = await runner2.run("org_1", "acme", "run_1", worker_id="w2", prompt="charge")

    assert final.status is RunStatus.SUCCEEDED
    assert side_effects == ["charge_once"]
    assert (
        int(await fake_redis.get(keys.fence_key("org_1", "acme", "run_1")) or "0") == 2
    )

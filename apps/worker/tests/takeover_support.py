"""Fakes and helpers for tests that kill a worker and let another take over."""

import asyncio
from collections.abc import Awaitable, Sequence
from typing import ClassVar

import fakeredis.aioredis
import pytest
from contracts import RunConfig, RunState, ToolCall, keys
from contracts._types import ContractModel
from worker.events import WorkerEventStore
from worker.llm import ChatMessage, LLMResponse, StopReason, ToolSpec, Usage
from worker.loop import AgentRunner
from worker.scheduler import RoundRobinScheduler

FakeRedis = fakeredis.aioredis.FakeRedis
CHARGE = ToolCall(id="c1", name="charge", arguments={"value": "order-1"})


class KilledError(BaseException):
    """Stands in for SIGKILL: ordinary `except Exception` handlers never see it."""


class ChargeInput(ContractModel):
    value: str


class ChargeTool:
    name: ClassVar[str] = "charge"
    description: ClassVar[str] = "Charge an order."
    InputModel: ClassVar[type[ChargeInput]] = ChargeInput
    OutputModel: ClassVar[type[ChargeInput]] = ChargeInput
    side_effecting: ClassVar[bool] = True

    def __init__(self, *, die_after_charging: bool = False) -> None:
        self.charged: list[str] = []
        self.die_after_charging = die_after_charging

    async def run(self, args: ChargeInput) -> ChargeInput:
        self.charged.append(args.value)
        if self.die_after_charging:
            raise KilledError
        return args


class StepLLM:
    """Answers by turn, like a real model that is given the conversation so far."""

    def __init__(self, *turns: LLMResponse, delay_s: float = 0.0) -> None:
        self.turns = turns
        self.delay_s = delay_s
        self.asked: list[int] = []

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec] = (),
        *,
        system: str | None = None,
        max_tokens: int,
    ) -> LLMResponse:
        turn = sum(m.role == "assistant" for m in messages)
        self.asked.append(turn)
        await asyncio.sleep(self.delay_s)
        return self.turns[turn]


def answer(*calls: ToolCall) -> LLMResponse:
    return LLMResponse(
        text="" if calls else "done",
        tool_calls=list(calls),
        stop_reason=StopReason.TOOL_USE if calls else StopReason.END_TURN,
        usage=Usage(input_tokens=5, output_tokens=5),
        model="scripted",
    )


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


async def queue_run(redis: FakeRedis, config: RunConfig | None = None) -> None:
    state = RunState(
        run_id="run_1", org_id="org_1", tenant_id="acme", config=config or RunConfig()
    )
    await redis.hset(  # type: ignore[misc]
        keys.run_key("org_1", "acme", "run_1"),
        mapping={"state": state.model_dump_json(), "version": "0"},
    )
    await redis.xadd(keys.tenant_queue_key("org_1", "acme"), {"run_id": "run_1"})
    await WorkerEventStore(redis).append_event("org_1", "acme", "run_1", "run.queued")


def worker(
    redis: FakeRedis, clock: Clock, name: str, llm: StepLLM, tool: ChargeTool
) -> RoundRobinScheduler:
    runner = AgentRunner(redis, llm=llm, tools=[tool])
    return RoundRobinScheduler(redis, runner, worker_id=name, clock=clock)


async def dies(redis: FakeRedis, clock: Clock, work: Awaitable[object]) -> None:
    """Run a worker to its death, then let its lease expire."""
    with pytest.raises(KilledError):
        await work
    await redis.delete(keys.lease_key("org_1", "acme", "run_1"))
    clock.now += 31


async def event_types(redis: FakeRedis) -> list[str]:
    events = await WorkerEventStore(redis).list_events("org_1", "acme", "run_1")
    return [event.type for event in events]


def kill(*_args: object, **_kwargs: object) -> None:
    raise KilledError

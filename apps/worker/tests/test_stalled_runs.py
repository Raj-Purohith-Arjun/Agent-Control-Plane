"""A dead worker's run goes back on the queue, once, and within a limit."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable

import pytest
from contracts import HaltReason, RunConfig, RunStatus, keys
from takeover_support import (
    CHARGE,
    ChargeTool,
    Clock,
    FakeRedis,
    StepLLM,
    answer,
    dies,
    event_types,
    kill,
    queue_run,
    worker,
)
from worker.loop import AgentRunner


@pytest.fixture
async def redis() -> AsyncGenerator[FakeRedis, None]:
    client = FakeRedis(decode_responses=True)
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
def clock() -> Clock:
    return Clock()


async def test_only_one_of_many_workers_takes_over(
    redis: FakeRedis, clock: Clock
) -> None:
    await queue_run(redis)
    tool = ChargeTool()
    llm = StepLLM(answer(CHARGE), answer())
    # Dies after leaving the queue, before taking a lease.
    assert await worker(redis, clock, "w0", llm, tool).claim_next() is not None
    clock.now += 31

    workers = [worker(redis, clock, f"w{n}", llm, tool) for n in range(1, 6)]
    # Every worker has already seen the run as stalled when the first one acts.
    await asyncio.gather(
        *(w.recovery._recover("org_1", "acme", "run_1") for w in workers)
    )
    assert await redis.xlen(keys.tenant_queue_key("org_1", "acme")) == 1

    results = await asyncio.gather(*(w.run_once() for w in workers))
    assert [r[1].status for r in results if r is not None] == [RunStatus.SUCCEEDED]
    assert tool.charged == ["order-1"]
    assert (await event_types(redis)).count("run.completed") == 1


async def test_slow_step_keeps_its_lease_and_is_not_taken_over(
    redis: FakeRedis, clock: Clock
) -> None:
    await queue_run(redis)
    tool = ChargeTool()
    slow = worker(redis, clock, "w1", StepLLM(answer(), delay_s=0.4), tool)
    slow.lease_ttl_ms = 120
    running = asyncio.create_task(slow.run_once())
    await asyncio.sleep(0.25)  # Two lease lifetimes into one model call.

    clock.now += 31
    idle = worker(redis, clock, "w2", StepLLM(answer()), tool)
    assert await idle.run_once() is None

    result = await running
    assert result is not None and result[1].status is RunStatus.SUCCEEDED


async def test_run_that_keeps_killing_workers_fails_after_the_limit(
    redis: FakeRedis, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    await queue_run(redis)
    llm = StepLLM(answer(CHARGE), answer())
    for attempt in range(4):  # The first try plus three takeovers.
        doomed = worker(redis, clock, f"w{attempt}", llm, ChargeTool())
        monkeypatch.setattr(doomed.runner, "_run_loop", kill)
        await dies(redis, clock, doomed.run_once())

    last = worker(redis, clock, "w9", llm, ChargeTool())
    assert await last.run_once() is None
    state = await last.runner.leases.get_run("org_1", "acme", "run_1")
    assert (state.status, state.halt_reason) == (RunStatus.FAILED, HaltReason.ERROR)
    assert (await event_types(redis)).count("run.failed") == 1

    clock.now += 60
    assert await last.run_once() is None
    assert (await event_types(redis)).count("run.failed") == 1


async def _die_before_event(runner: AgentRunner) -> None:
    runner.lifecycle.emit_terminal = kill  # type: ignore[method-assign,assignment]


async def _die_before_success(runner: AgentRunner) -> None:
    runner.lifecycle.succeed = kill  # type: ignore[method-assign,assignment]


@pytest.mark.parametrize("sabotage", [_die_before_event, _die_before_success])
async def test_finished_work_is_completed_without_asking_the_model_again(
    redis: FakeRedis,
    clock: Clock,
    sabotage: Callable[[AgentRunner], Awaitable[None]],
) -> None:
    await queue_run(redis)
    first = worker(redis, clock, "w1", StepLLM(answer()), ChargeTool())
    await sabotage(first.runner)
    await dies(redis, clock, first.run_once())

    llm = StepLLM()
    second = worker(redis, clock, "w2", llm, ChargeTool())
    await second.run_once()

    state = await second.runner.leases.get_run("org_1", "acme", "run_1")
    assert state.status is RunStatus.SUCCEEDED
    assert llm.asked == []
    assert (await event_types(redis)).count("run.completed") == 1
    assert await redis.zcard(keys.tenant_inflight_key("org_1", "acme")) == 0


async def test_time_spent_before_the_takeover_counts_towards_the_budget(
    redis: FakeRedis, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    await queue_run(redis, RunConfig(max_wall_clock_s=60))
    llm = StepLLM(answer(CHARGE), answer())
    first = worker(redis, clock, "w1", llm, ChargeTool())
    ticks = iter([0.0, 0.0])
    first.runner.clock = lambda: next(ticks, 61.0)
    monkeypatch.setattr(first.runner.lifecycle, "advance", kill)
    await dies(redis, clock, first.run_once())

    second = worker(redis, clock, "w2", llm, ChargeTool())
    second.runner.clock = lambda: 0.0
    monkeypatch.undo()
    result = await second.run_once()
    assert result is not None
    assert result[1].halt_reason is HaltReason.MAX_WALL_CLOCK

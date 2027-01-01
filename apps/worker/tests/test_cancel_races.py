"""However a cancel and a worker interleave, a run ends once and nobody crashes."""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any

import pytest
from api.app import app, get_redis
from api.auth import mint_token
from api.events import EventStore
from api.runs import RunStore
from contracts import TERMINAL_EVENT_TYPES, RunConfig, RunStatus, keys
from httpx import ASGITransport, AsyncClient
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
from worker.llm import LLMResponse

SECRET = "test-jwt-secret-with-at-least-32-bytes"
Cancel = Callable[[], Awaitable[int]]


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


@pytest.fixture
async def cancel(
    redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[Cancel, None]:
    """Cancel run_1 through the real API and return the HTTP status."""
    monkeypatch.setenv("JWT_SECRET", SECRET)
    token = mint_token(
        org_id="org_1", tenant_id="acme", scopes=["runs:write"], secret=SECRET
    )
    app.dependency_overrides[get_redis] = lambda: redis
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:

        async def send() -> int:
            return (await client.post("/v1/runs/run_1/cancel")).status_code

        yield send
    app.dependency_overrides.clear()


class CancelledMidCallLLM(StepLLM):
    """The user cancels while the model is still answering."""

    def __init__(self, cancel: Cancel, *turns: LLMResponse) -> None:
        super().__init__(*turns)
        self.cancel = cancel

    async def complete(self, *args: Any, **kwargs: Any) -> LLMResponse:
        response = await super().complete(*args, **kwargs)
        if len(self.asked) == 1:
            assert await self.cancel() == 200
        return response


async def _assert_ended_once(redis: FakeRedis, status: RunStatus, event: str) -> None:
    state = await RunStore(redis).get_run("org_1", "acme", "run_1")
    assert state.status is status
    types = await event_types(redis)
    assert [t for t in types if t in TERMINAL_EVENT_TYPES] == [event]
    assert types[-1] == event


async def test_cancel_during_a_model_call_does_not_crash_the_worker(
    redis: FakeRedis, clock: Clock, cancel: Cancel
) -> None:
    await queue_run(redis)
    tool = ChargeTool()
    llm = CancelledMidCallLLM(cancel, answer(CHARGE), answer())
    busy = worker(redis, clock, "w1", llm, tool)

    assert await busy.run_once() is None

    await _assert_ended_once(redis, RunStatus.CANCELLED, "run.cancelled")
    assert tool.charged == []
    clock.now += 31
    assert await busy.run_once() is None  # Still working, and tidies up.
    assert await redis.zcard(keys.tenant_inflight_key("org_1", "acme")) == 0
    await _assert_ended_once(redis, RunStatus.CANCELLED, "run.cancelled")


@pytest.mark.parametrize(
    ("config", "tool", "status", "event"),
    [
        (RunConfig(), ChargeTool(), RunStatus.SUCCEEDED, "run.completed"),
        (RunConfig(max_steps=1), ChargeTool(), RunStatus.HALTED, "run.halted"),
        (RunConfig(), None, RunStatus.FAILED, "run.failed"),
    ],
)
async def test_finished_run_cannot_be_cancelled(
    redis: FakeRedis,
    clock: Clock,
    cancel: Cancel,
    config: RunConfig,
    tool: ChargeTool | None,
    status: RunStatus,
    event: str,
) -> None:
    await queue_run(redis, config)
    llm = StepLLM(answer(CHARGE), answer())
    if tool is None:  # A side effect with an unknown outcome fails the run.
        doomed = worker(redis, clock, "w0", llm, ChargeTool(die_after_charging=True))
        await dies(redis, clock, doomed.run_once())
    result = await worker(redis, clock, "w1", llm, tool or ChargeTool()).run_once()
    assert result is not None

    assert await cancel() == 409
    assert await RunStore(redis).get_run("org_1", "acme", "run_1") == result[1]
    await _assert_ended_once(redis, status, event)


async def test_worker_logging_the_cancel_first_does_not_fail_the_request(
    redis: FakeRedis, clock: Clock, cancel: Cancel, monkeypatch: pytest.MonkeyPatch
) -> None:
    await queue_run(redis)
    idle = worker(redis, clock, "w1", StepLLM(), ChargeTool())
    append = EventStore.append_event

    async def append_late(self: EventStore, *args: Any, **kwargs: Any) -> Any:
        await idle.run_once()  # Between the API's state write and its event.
        return await append(self, *args, **kwargs)

    monkeypatch.setattr(EventStore, "append_event", append_late)
    assert await cancel() == 200
    await _assert_ended_once(redis, RunStatus.CANCELLED, "run.cancelled")


async def test_many_cancels_at_once_end_the_run_once(
    redis: FakeRedis, cancel: Cancel
) -> None:
    await queue_run(redis)
    codes = await asyncio.gather(*(cancel() for _ in range(5)))
    assert 200 in codes and set(codes) <= {200, 409}
    await _assert_ended_once(redis, RunStatus.CANCELLED, "run.cancelled")


@pytest.mark.parametrize("moment", ["stalled", "requeued", "resumed"])
async def test_cancel_during_a_takeover_ends_the_run_once(
    redis: FakeRedis,
    clock: Clock,
    cancel: Cancel,
    monkeypatch: pytest.MonkeyPatch,
    moment: str,
) -> None:
    await queue_run(redis)
    tool = ChargeTool()
    first = worker(redis, clock, "w1", StepLLM(answer(CHARGE)), tool)
    monkeypatch.setattr(first.runner.lifecycle, "advance", kill)
    await dies(redis, clock, first.run_once())

    llm: StepLLM = StepLLM()
    if moment == "resumed":
        llm = CancelledMidCallLLM(cancel, answer(), answer())
    second = worker(redis, clock, "w2", llm, tool)
    if moment == "requeued":
        await second.recovery.sweep()
        assert await redis.xlen(keys.tenant_queue_key("org_1", "acme")) == 1
    if moment != "resumed":
        assert await cancel() == 200

    for _ in range(2):
        await second.run_once()
        clock.now += 31
    await second.run_once()

    await _assert_ended_once(redis, RunStatus.CANCELLED, "run.cancelled")
    assert tool.charged == ["order-1"]
    assert len(llm.asked) == (1 if moment == "resumed" else 0)
    assert await redis.zcard(keys.tenant_inflight_key("org_1", "acme")) == 0


async def test_cancel_while_recovery_gives_up_on_a_run_ends_it_once(
    redis: FakeRedis, clock: Clock, cancel: Cancel, monkeypatch: pytest.MonkeyPatch
) -> None:
    await queue_run(redis)
    last = worker(redis, clock, "w1", StepLLM(), ChargeTool())
    last.recovery.max_takeovers = 0
    assert await last.claim_next() is not None
    clock.now += 31
    halt = last.runner.lifecycle.halt

    async def halt_late(*args: Any, **kwargs: Any) -> Any:
        assert await cancel() == 200
        return await halt(*args, **kwargs)

    monkeypatch.setattr(last.runner.lifecycle, "halt", halt_late)
    assert await last.run_once() is None
    clock.now += 31
    assert await last.run_once() is None

    await _assert_ended_once(redis, RunStatus.CANCELLED, "run.cancelled")
    assert await redis.zcard(keys.tenant_inflight_key("org_1", "acme")) == 0


async def test_cancel_saved_but_never_logged_still_gets_its_final_event(
    redis: FakeRedis, clock: Clock
) -> None:
    await queue_run(redis)
    idle = worker(redis, clock, "w1", StepLLM(), ChargeTool())
    assert await idle.claim_next() is not None
    await RunStore(redis).cancel_run("org_1", "acme", "run_1")  # Then the API dies.
    clock.now += 31

    await idle.run_once()
    await _assert_ended_once(redis, RunStatus.CANCELLED, "run.cancelled")

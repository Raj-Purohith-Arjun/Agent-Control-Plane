"""Taking over a dead worker's run never fires a side effect twice."""

from collections.abc import AsyncGenerator
from datetime import timedelta

import pytest
from contracts import HaltReason, RunStatus, keys
from contracts._types import utc_now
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
from worker.checkpoint import PendingStep
from worker.lease import LeaseManager, StaleFenceError
from worker.tool_runner import execute_tool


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


@pytest.mark.parametrize(
    ("component", "method", "asked_again"),
    [
        ("checkpoints", "save", [1]),  # tool ran, step not checkpointed
        ("lifecycle", "advance", [1]),  # step checkpointed, not counted
    ],
)
async def test_run_resumes_on_another_worker_without_repeating_side_effects(
    redis: FakeRedis,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    component: str,
    method: str,
    asked_again: list[int],
) -> None:
    await queue_run(redis)
    tool = ChargeTool()
    first = worker(redis, clock, "w1", StepLLM(answer(CHARGE)), tool)
    monkeypatch.setattr(getattr(first.runner, component), method, kill)
    await dies(redis, clock, first.run_once())
    assert tool.charged == ["order-1"]

    # A model asked again may answer differently, which would charge twice.
    other = CHARGE.model_copy(update={"arguments": {"value": "order-1-again"}})
    llm = StepLLM(answer(other), answer())
    result = await worker(redis, clock, "w2", llm, tool).run_once()

    assert result is not None
    _, final = result
    assert (final.status, final.step, final.tokens_used) == (RunStatus.SUCCEEDED, 2, 20)
    assert tool.charged == ["order-1"]
    assert llm.asked == asked_again
    assert await redis.zcard(keys.tenant_inflight_key("org_1", "acme")) == 0


async def test_side_effect_with_unknown_outcome_fails_the_run_instead_of_repeating(
    redis: FakeRedis, clock: Clock
) -> None:
    await queue_run(redis)
    first_tool = ChargeTool(die_after_charging=True)
    llm = StepLLM(answer(CHARGE), answer())
    await dies(redis, clock, worker(redis, clock, "w1", llm, first_tool).run_once())

    tool = ChargeTool()
    result = await worker(redis, clock, "w2", llm, tool).run_once()

    assert result is not None
    assert result[1].status is RunStatus.FAILED
    assert result[1].halt_reason is HaltReason.ERROR
    assert (first_tool.charged, tool.charged) == (["order-1"], [])
    assert (await event_types(redis))[-2:] == ["tool.error", "run.failed"]


async def test_side_effect_is_not_repeated_once_its_record_may_have_expired(
    redis: FakeRedis, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = utc_now()
    pending = PendingStep(response=answer(CHARGE), saved_at=now)
    assert not pending.records_expired(now + timedelta(hours=23))
    assert pending.records_expired(now + timedelta(hours=24))

    await queue_run(redis)
    tool = ChargeTool()
    llm = StepLLM(answer(CHARGE), answer())
    first = worker(redis, clock, "w1", llm, tool)
    monkeypatch.setattr(first.runner.checkpoints, "save", kill)
    await dies(redis, clock, first.run_once())
    async for key in redis.scan_iter(match="*:idem:*"):
        await redis.delete(key)
    monkeypatch.setattr(PendingStep, "records_expired", lambda _self: True)

    result = await worker(redis, clock, "w2", llm, tool).run_once()
    assert result is not None
    assert result[1].status is RunStatus.FAILED
    assert tool.charged == ["order-1"]


async def test_replaced_worker_cannot_start_a_side_effect(redis: FakeRedis) -> None:
    leases = LeaseManager(redis)
    old = await leases.claim_run("org_1", "acme", "run_1", worker_id="w1")
    await redis.delete(keys.lease_key("org_1", "acme", "run_1"))
    assert old is not None
    assert await leases.claim_run("org_1", "acme", "run_1", worker_id="w2") is not None

    tool = ChargeTool()
    with pytest.raises(StaleFenceError):
        await execute_tool(
            redis,
            {"charge": tool},
            org_id="org_1",
            tenant_id="acme",
            run_id="run_1",
            step=1,
            call=CHARGE,
            fence_token=old.fence_token,
        )
    assert tool.charged == []

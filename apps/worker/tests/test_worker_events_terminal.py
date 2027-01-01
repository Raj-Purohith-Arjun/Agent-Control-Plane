from collections.abc import AsyncGenerator

import fakeredis.aioredis
import pytest
from contracts import EventType, keys
from pydantic import JsonValue
from worker.events import EventStreamClosedError, WorkerEventStore


@pytest.fixture
async def fake_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        yield redis
    finally:
        await redis.aclose()


@pytest.mark.parametrize(
    ("terminal_type", "payload"),
    [
        ("run.completed", None),
        ("run.failed", {"halt_reason": "error"}),
        ("run.halted", {"halt_reason": "max_steps"}),
        ("run.cancelled", {"halt_reason": "cancelled"}),
    ],
)
async def test_append_after_terminal_event_rejected(
    fake_redis: fakeredis.aioredis.FakeRedis,
    terminal_type: EventType,
    payload: dict[str, JsonValue] | None,
) -> None:
    store = WorkerEventStore(fake_redis)
    await store.append_event("org_1", "acme", "run_1", "run.queued")
    await store.append_event("org_1", "acme", "run_1", terminal_type, payload)

    stream_key = keys.run_events_key("org_1", "acme", "run_1")
    before = await fake_redis.xrange(stream_key, "-", "+")

    with pytest.raises(EventStreamClosedError):
        await store.append_event("org_1", "acme", "run_1", "step.started", {"step": 1})

    after = await fake_redis.xrange(stream_key, "-", "+")
    assert after == before

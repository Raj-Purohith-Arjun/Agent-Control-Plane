"""The append script closes a stream after exactly contracts.TERMINAL_EVENT_TYPES."""

import importlib.util
from collections.abc import AsyncGenerator
from types import ModuleType
from typing import get_args

import contracts
import fakeredis.aioredis
import pytest
import worker.events
from api.events import EventStore
from contracts import TERMINAL_EVENT_TYPES, EventType, keys
from worker.events import EventStreamClosedError, WorkerEventStore

STREAM = keys.run_events_key("org_1", "acme", "run_1")
NON_TERMINAL = sorted(set(get_args(EventType)) - TERMINAL_EVENT_TYPES)

both_stores = pytest.mark.parametrize("store_type", [WorkerEventStore, EventStore])


@pytest.fixture
async def fake_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        yield redis
    finally:
        await redis.aclose()


def _fresh_worker_events() -> ModuleType:
    """Load a private copy of worker/events.py, so its script is built again."""
    spec = importlib.util.spec_from_file_location(
        "fresh_worker_events", worker.events.__file__
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@both_stores
@pytest.mark.parametrize("terminal_type", sorted(TERMINAL_EVENT_TYPES))
async def test_append_after_terminal_type_is_rejected(
    fake_redis: fakeredis.aioredis.FakeRedis,
    store_type: type[WorkerEventStore] | type[EventStore],
    terminal_type: EventType,
) -> None:
    store = store_type(fake_redis)
    await store.append_event("org_1", "acme", "run_1", "run.queued")
    await store.append_event("org_1", "acme", "run_1", terminal_type)
    assert await fake_redis.xlen(STREAM) == 2

    with pytest.raises(EventStreamClosedError):
        await store.append_event("org_1", "acme", "run_1", "step.started", {"step": 1})

    assert await fake_redis.xlen(STREAM) == 2


@both_stores
@pytest.mark.parametrize("last_type", NON_TERMINAL)
async def test_append_after_non_terminal_type_is_allowed(
    fake_redis: fakeredis.aioredis.FakeRedis,
    store_type: type[WorkerEventStore] | type[EventStore],
    last_type: EventType,
) -> None:
    store = store_type(fake_redis)
    await store.append_event("org_1", "acme", "run_1", last_type)

    event = await store.append_event(
        "org_1", "acme", "run_1", "step.started", {"step": 1}
    )

    assert event.seq == 2
    assert await fake_redis.xlen(STREAM) == 2


async def test_type_added_to_terminal_event_types_closes_the_stream(
    fake_redis: fakeredis.aioredis.FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    added: EventType = "checkpoint.saved"
    assert added not in TERMINAL_EVENT_TYPES
    monkeypatch.setattr(
        contracts, "TERMINAL_EVENT_TYPES", TERMINAL_EVENT_TYPES | {added}
    )
    module = _fresh_worker_events()
    store = module.WorkerEventStore(fake_redis)
    await store.append_event("org_1", "acme", "run_1", added)

    with pytest.raises(module.EventStreamClosedError):
        await store.append_event("org_1", "acme", "run_1", "step.started", {"step": 1})

    assert await fake_redis.xlen(STREAM) == 1

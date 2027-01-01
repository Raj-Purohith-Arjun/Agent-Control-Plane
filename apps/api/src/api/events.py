"""Redis-stream event log and resumable SSE streaming."""

from collections.abc import AsyncIterator
from typing import cast

from contracts import TERMINAL_EVENT_TYPES, Event, EventType, keys
from contracts._types import ContractModel
from pydantic import JsonValue
from redis.asyncio import Redis
from worker.events import WorkerEventStore, _row_to_event


class EventPage(ContractModel):
    items: list[Event]
    next_after_seq: int | None = None


def format_sse(event: Event) -> str:
    """Format an Event as a standard SSE frame with id set to event.seq."""
    return f"id: {event.seq}\nevent: {event.type}\ndata: {event.model_dump_json()}\n\n"


class EventStore:
    """Tenant-scoped Redis Stream event log with monotonic per-run sequences."""

    def __init__(self, redis: Redis) -> None:
        self.redis = redis
        self._appender = WorkerEventStore(redis)

    async def append_event(
        self,
        org_id: str,
        tenant_id: str,
        run_id: str,
        event_type: EventType,
        payload: dict[str, JsonValue] | None = None,
    ) -> Event:
        return await self._appender.append_event(
            org_id, tenant_id, run_id, event_type, payload
        )

    async def list_events(
        self,
        org_id: str,
        tenant_id: str,
        run_id: str,
        after_seq: int = 0,
        limit: int = 50,
    ) -> EventPage:
        min_id = f"({after_seq}-0" if after_seq > 0 else "-"
        rows = (
            await self.redis.xrange(
                keys.run_events_key(org_id, tenant_id, run_id),
                min=min_id,
                max="+",
                count=limit + 1,
            )
        ) or []
        has_more = len(rows) > limit
        items = [
            _row_to_event(tenant_id, run_id, fields)
            for _, fields in rows[:limit]
            if fields is not None
        ]
        next_after_seq = items[-1].seq if has_more and items else None
        return EventPage(items=items, next_after_seq=next_after_seq)

    async def stream_events(
        self,
        org_id: str,
        tenant_id: str,
        run_id: str,
        after_seq: int = 0,
        block_ms: int = 30000,
    ) -> AsyncIterator[Event]:
        stream_key = keys.run_events_key(org_id, tenant_id, run_id)
        min_id = f"({after_seq}-0" if after_seq > 0 else "-"
        last_seq = after_seq

        backlog = (await self.redis.xrange(stream_key, min=min_id, max="+")) or []
        for _, fields in backlog:
            if fields is None:
                continue
            event = _row_to_event(tenant_id, run_id, fields)
            last_seq = event.seq
            yield event
            if event.type in TERMINAL_EVENT_TYPES:
                return

        while True:
            batches = cast(
                list[tuple[str, list[tuple[str, dict[str, str]]]]],
                await self.redis.xread(
                    {stream_key: f"{last_seq}-0"},
                    block=block_ms,
                    count=100,
                )
                or [],
            )
            if not batches:
                continue
            for _, entries in batches:
                for _, entry_fields in entries:
                    event = _row_to_event(tenant_id, run_id, entry_fields)
                    last_seq = event.seq
                    yield event
                    if event.type in TERMINAL_EVENT_TYPES:
                        return

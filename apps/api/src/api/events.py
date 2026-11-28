"""Redis-stream event log and resumable SSE streaming."""

import json
from collections.abc import AsyncIterator, Mapping
from typing import Any, cast

from contracts import Event, EventType, keys
from contracts._types import ContractModel, utc_now
from pydantic import JsonValue
from redis.asyncio import Redis

TERMINAL_EVENT_TYPES: frozenset[str] = frozenset(
    {"run.halted", "run.completed", "run.failed", "run.cancelled"}
)

_APPEND_EVENT_SCRIPT = """
local last = redis.call('XREVRANGE', KEYS[1], '+', '-', 'COUNT', 1)
local next_seq = 1
if #last > 0 then
    local last_id = last[1][1]
    local dash = string.find(last_id, '-', 1, true)
    local major = dash and tonumber(string.sub(last_id, 1, dash - 1)) or tonumber(last_id)
    next_seq = major + 1
end
local stream_id = tostring(next_seq) .. '-0'
redis.call(
    'XADD',
    KEYS[1],
    stream_id,
    'seq', tostring(next_seq),
    'type', ARGV[1],
    'ts', ARGV[2],
    'payload', ARGV[3]
)
return next_seq
"""


class EventPage(ContractModel):
    items: list[Event]
    next_after_seq: int | None = None


def format_sse(event: Event) -> str:
    """Format an Event as a standard SSE frame with id set to event.seq."""
    return f"id: {event.seq}\nevent: {event.type}\ndata: {event.model_dump_json()}\n\n"


def _row_to_event(tenant_id: str, run_id: str, fields: Mapping[Any, Any]) -> Event:
    raw_payload = fields.get("payload", "{}")
    payload: dict[str, JsonValue] = (
        json.loads(raw_payload) if isinstance(raw_payload, str) else {}
    )
    return Event(
        seq=int(fields["seq"]),
        run_id=run_id,
        tenant_id=tenant_id,
        type=cast(EventType, str(fields["type"])),
        ts=fields["ts"],
        payload=payload,
    )


class EventStore:
    """Tenant-scoped Redis Stream event log with monotonic per-run sequences."""

    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def append_event(
        self,
        tenant_id: str,
        run_id: str,
        event_type: EventType,
        payload: dict[str, JsonValue] | None = None,
    ) -> Event:
        ts = utc_now()
        body = {} if payload is None else payload
        seq = cast(
            int,
            await self.redis.eval(  # type: ignore[misc]
                _APPEND_EVENT_SCRIPT,
                1,
                keys.run_events_key(tenant_id, run_id),
                event_type,
                ts.isoformat(),
                json.dumps(body, separators=(",", ":")),
            ),
        )
        return Event(
            seq=int(seq),
            run_id=run_id,
            tenant_id=tenant_id,
            type=event_type,
            ts=ts,
            payload=body,
        )

    async def list_events(
        self,
        tenant_id: str,
        run_id: str,
        after_seq: int = 0,
        limit: int = 50,
    ) -> EventPage:
        min_id = f"({after_seq}-0" if after_seq > 0 else "-"
        rows = (
            await self.redis.xrange(
                keys.run_events_key(tenant_id, run_id),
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
        tenant_id: str,
        run_id: str,
        after_seq: int = 0,
        block_ms: int = 30000,
    ) -> AsyncIterator[Event]:
        stream_key = keys.run_events_key(tenant_id, run_id)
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

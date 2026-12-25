"""Redis-stream event log and resumable SSE streaming."""

import json
from collections.abc import AsyncIterator, Mapping
from typing import Any, cast

from contracts import (
    GENESIS_HASH,
    TERMINAL_EVENT_TYPES,
    Event,
    EventType,
    canonical_json,
    compute_event_hash,
    keys,
)
from contracts._types import ContractModel, utc_now
from pydantic import JsonValue
from redis.asyncio import Redis
from worker.events import EventStreamClosedError

_APPEND_EVENT_SCRIPT = """
local last = redis.call('XREVRANGE', KEYS[1], '+', '-', 'COUNT', 1)
local next_seq = 1
if #last > 0 then
    local fields = last[1][2]
    for i = 1, #fields, 2 do
        if fields[i] == 'type' then
            local t = fields[i + 1]
            if t == 'run.halted' or t == 'run.completed' or t == 'run.failed' or t == 'run.cancelled' then
                return -1
            end
            break
        end
    end
    local last_id = last[1][1]
    local dash = string.find(last_id, '-', 1, true)
    local major = dash and tonumber(string.sub(last_id, 1, dash - 1)) or tonumber(last_id)
    next_seq = major + 1
end
if next_seq ~= tonumber(ARGV[4]) then
    return 0
end
local stream_id = tostring(next_seq) .. '-0'
redis.call(
    'XADD',
    KEYS[1],
    stream_id,
    'seq', tostring(next_seq),
    'type', ARGV[1],
    'ts', ARGV[2],
    'payload', ARGV[3],
    'prev_hash', ARGV[5],
    'event_hash', ARGV[6]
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
        canonical = canonical_json(body)
        stream_key = keys.run_events_key(tenant_id, run_id)

        for _ in range(5):
            last = await self.redis.xrevrange(stream_key, "+", "-", count=1)
            if last and last[0][1] is not None:
                last_fields = last[0][1]
                expected_seq = int(last_fields["seq"]) + 1
                prev_hash = str(last_fields.get("event_hash", GENESIS_HASH))
            else:
                expected_seq = 1
                prev_hash = GENESIS_HASH

            event_hash = compute_event_hash(
                expected_seq, event_type, canonical, prev_hash
            )
            seq = cast(
                int,
                await self.redis.eval(  # type: ignore[misc]
                    _APPEND_EVENT_SCRIPT,
                    1,
                    stream_key,
                    event_type,
                    ts.isoformat(),
                    canonical,
                    str(expected_seq),
                    prev_hash,
                    event_hash,
                ),
            )
            if seq == -1:
                raise EventStreamClosedError(
                    f"event stream {stream_key} is already closed"
                )
            if seq > 0:
                return Event(
                    seq=int(seq),
                    run_id=run_id,
                    tenant_id=tenant_id,
                    type=event_type,
                    ts=ts,
                    payload=body,
                )
        raise RuntimeError(f"failed to append event to {stream_key} after retries")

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

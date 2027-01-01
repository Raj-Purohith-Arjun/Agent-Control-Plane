"""Worker Redis-stream event appender compatible with the API SSE event log."""

import json
from collections.abc import Mapping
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
from contracts._types import utc_now
from pydantic import JsonValue
from redis.asyncio import Redis

# Sorted so the script text, and so its SHA, is the same in every process.
_IS_TERMINAL = " or ".join(f"t == '{name}'" for name in sorted(TERMINAL_EVENT_TYPES))

_APPEND_EVENT_SCRIPT = f"""
local last = redis.call('XREVRANGE', KEYS[1], '+', '-', 'COUNT', 1)
local next_seq = 1
if #last > 0 then
    local fields = last[1][2]
    for i = 1, #fields, 2 do
        if fields[i] == 'type' then
            local t = fields[i + 1]
            if {_IS_TERMINAL} then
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


class EventStreamClosedError(Exception):
    """Raised when appending to a stream whose last event is terminal."""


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


class WorkerEventStore:
    """Appends monotonic 1-based events to a run's event stream."""

    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def append_event(
        self,
        org_id: str,
        tenant_id: str,
        run_id: str,
        event_type: EventType,
        payload: dict[str, JsonValue] | None = None,
    ) -> Event:
        ts = utc_now()
        body = {} if payload is None else payload
        canonical = canonical_json(body)
        stream_key = keys.run_events_key(org_id, tenant_id, run_id)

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
        self, org_id: str, tenant_id: str, run_id: str
    ) -> list[Event]:
        rows = (
            await self.redis.xrange(
                keys.run_events_key(org_id, tenant_id, run_id), "-", "+"
            )
        ) or []
        return [
            _row_to_event(tenant_id, run_id, fields)
            for _, fields in rows
            if fields is not None
        ]

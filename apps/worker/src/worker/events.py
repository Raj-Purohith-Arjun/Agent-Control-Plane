"""Worker Redis-stream event appender compatible with the API SSE event log."""

import json
from collections.abc import Mapping
from typing import Any, cast

from contracts import Event, EventType, keys
from contracts._types import utc_now
from pydantic import JsonValue
from redis.asyncio import Redis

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
    """Appends monotonic 1-based events to t:{tenant}:run:{run_id}:events."""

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

    async def list_events(self, tenant_id: str, run_id: str) -> list[Event]:
        rows = (
            await self.redis.xrange(keys.run_events_key(tenant_id, run_id), "-", "+")
        ) or []
        return [
            _row_to_event(tenant_id, run_id, fields)
            for _, fields in rows
            if fields is not None
        ]

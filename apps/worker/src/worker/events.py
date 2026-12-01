"""Worker Redis-stream event appender compatible with the API SSE event log."""

import hashlib
import json
from collections.abc import Mapping
from typing import Any, cast

from contracts import Event, EventType, keys
from contracts._types import utc_now
from pydantic import JsonValue
from redis.asyncio import Redis

GENESIS_HASH = "0" * 64

_APPEND_EVENT_SCRIPT = """
local last = redis.call('XREVRANGE', KEYS[1], '+', '-', 'COUNT', 1)
local next_seq = 1
if #last > 0 then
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


def compute_event_hash(
    seq: int, event_type: str, canonical_payload: str, prev_hash: str
) -> str:
    """Compute SHA-256 link hash over (seq, type, canonical_payload, prev_hash)."""
    raw = f"{seq}:{event_type}:{canonical_payload}:{prev_hash}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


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
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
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

    async def list_events(self, tenant_id: str, run_id: str) -> list[Event]:
        rows = (
            await self.redis.xrange(keys.run_events_key(tenant_id, run_id), "-", "+")
        ) or []
        return [
            _row_to_event(tenant_id, run_id, fields)
            for _, fields in rows
            if fields is not None
        ]

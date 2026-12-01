"""Event-stream integrity and SHA-256 hash-chain verification for replay."""

import json
from collections.abc import Mapping, Sequence
from typing import Any

from contracts import (
    GENESIS_HASH,
    Event,
    compute_event_hash,
    validate_event_payload,
)

from worker.events import _row_to_event


class ReplayIntegrityError(Exception):
    """Raised when the recorded event stream fails integrity or chain checks."""


def _canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def verify_stream_integrity(
    tenant_id: str,
    run_id: str,
    rows: Sequence[tuple[Any, Mapping[Any, Any] | None]],
) -> list[Event]:
    """Verify monotonic 1..N sequence and SHA-256 hash chain over stream rows."""
    if not rows:
        raise ReplayIntegrityError("event stream is empty")

    events: list[Event] = []
    expected_prev = GENESIS_HASH
    for expected_seq, (_, fields) in enumerate(rows, start=1):
        if fields is None:
            raise ReplayIntegrityError(f"missing fields at seq {expected_seq}")
        try:
            seq = int(fields["seq"])
            event_type = str(fields["type"])
            raw_payload = str(fields.get("payload", "{}"))
            prev_hash = str(fields["prev_hash"])
            event_hash = str(fields["event_hash"])
            canonical = _canonical_json(json.loads(raw_payload))
        except (KeyError, ValueError, TypeError, RecursionError) as exc:
            raise ReplayIntegrityError(
                f"malformed event at seq {expected_seq}"
            ) from exc

        if seq != expected_seq:
            raise ReplayIntegrityError(
                f"sequence gap: expected {expected_seq}, got {seq}"
            )
        if prev_hash != expected_prev:
            raise ReplayIntegrityError(f"broken prev_hash link at seq {seq}")

        expected_hash = compute_event_hash(seq, event_type, canonical, prev_hash)
        if event_hash != expected_hash:
            raise ReplayIntegrityError(f"hash mismatch at seq {seq}")

        # A consistent hash proves nothing about shape, and ts is not hashed.
        try:
            event = _row_to_event(tenant_id, run_id, fields)
            validate_event_payload(event.type, event.payload)
        except (KeyError, ValueError, RecursionError) as exc:
            raise ReplayIntegrityError(f"malformed event at seq {seq}") from exc
        events.append(event)
        expected_prev = event_hash
    return events

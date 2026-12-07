"""The single definition of the event-log hash chain (unkeyed; see ADR 0005)."""

import hashlib
import json
from typing import Any

GENESIS_HASH = "0" * 64


def canonical_json(data: Any) -> str:
    """Serialize data deterministically with sorted keys and compact separators."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def compute_event_hash(
    seq: int, event_type: str, canonical_payload: str, prev_hash: str
) -> str:
    """Compute SHA-256 link hash over (seq, type, canonical_payload, prev_hash)."""
    raw = f"{seq}:{event_type}:{canonical_payload}:{prev_hash}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

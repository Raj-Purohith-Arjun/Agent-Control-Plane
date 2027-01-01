"""Single source of truth for Redis key construction.

Every Redis key in the platform MUST be built through this module, so each one is
`acp:{<org_id>}:t:<tenant_id>:...` with both ids checked by `SafeId`. The braces are
literal: they are the Redis Cluster hash tag that keeps an organization's keys in
one slot, which multi-key Lua scripts need (see ADR 0006).
"""

from pydantic import TypeAdapter

from contracts._types import SafeId

_SAFE_ID = TypeAdapter(SafeId)


def _safe(value: str) -> str:
    return _SAFE_ID.validate_python(value)


def _tenant_prefix(org_id: str, tenant_id: str) -> str:
    return f"acp:{{{_safe(org_id)}}}:t:{_safe(tenant_id)}"


def run_key(org_id: str, tenant_id: str, run_id: str) -> str:
    """Return the Redis hash key for a run's RunState."""
    return f"{_tenant_prefix(org_id, tenant_id)}:run:{_safe(run_id)}"


def run_events_key(org_id: str, tenant_id: str, run_id: str) -> str:
    """Return the Redis stream key for a run's event log."""
    return f"{_tenant_prefix(org_id, tenant_id)}:run:{_safe(run_id)}:events"


def tenant_queue_key(org_id: str, tenant_id: str) -> str:
    """Return the Redis stream key for a tenant's queued runs."""
    return f"{_tenant_prefix(org_id, tenant_id)}:queue"


def tenant_queue_scan_pattern() -> str:
    """Return the Redis SCAN pattern matching every organization's run queues."""
    return "acp:{*}:t:*:queue"


def tenant_inflight_key(org_id: str, tenant_id: str) -> str:
    """Return the Redis sorted-set key for a tenant's claimed, unfinished runs."""
    return f"{_tenant_prefix(org_id, tenant_id)}:inflight"


def tenant_inflight_scan_pattern() -> str:
    """Return the Redis SCAN pattern matching every organization's in-flight sets."""
    return "acp:{*}:t:*:inflight"


def tenant_runs_key(org_id: str, tenant_id: str) -> str:
    """Return the Redis sorted-set key indexing a tenant's runs."""
    return f"{_tenant_prefix(org_id, tenant_id)}:runs"


def lease_key(org_id: str, tenant_id: str, run_id: str) -> str:
    """Return the Redis key for a run's worker lease."""
    return f"{_tenant_prefix(org_id, tenant_id)}:lease:{_safe(run_id)}"


def fence_key(org_id: str, tenant_id: str, run_id: str) -> str:
    """Return the Redis key for a run's monotonic fencing token."""
    return f"{_tenant_prefix(org_id, tenant_id)}:fence:{_safe(run_id)}"


def checkpoint_key(org_id: str, tenant_id: str, run_id: str) -> str:
    """Return the Redis key for a run's latest step checkpoint."""
    return f"{_tenant_prefix(org_id, tenant_id)}:checkpoint:{_safe(run_id)}"


def quota_key(org_id: str, tenant_id: str, window: str) -> str:
    """Return the Redis key for a tenant's quota window."""
    return f"{_tenant_prefix(org_id, tenant_id)}:quota:{_safe(window)}"


def idempotency_key(org_id: str, tenant_id: str, key: str) -> str:
    """Return the Redis key for a tenant's idempotency record.

    `key` must be a sha256 hexdigest (64 lowercase hex chars), never a composite
    human-readable string. For tool calls the worker hashes canonical JSON of
    {run_id, step, tool, args}. The model chooses the tool and args, so they are
    part of the key, but its call id and text never are. For run creation the API
    hashes the client's Idempotency-Key header.
    """
    return f"{_tenant_prefix(org_id, tenant_id)}:idem:{_safe(key)}"

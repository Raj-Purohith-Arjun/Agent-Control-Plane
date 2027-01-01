"""Fair per-tenant round-robin scheduler and worker token quota accounting."""

import time
from bisect import bisect_right
from collections.abc import Callable
from datetime import datetime
from typing import cast

from contracts import RunState, keys
from contracts._types import utc_now
from redis.asyncio import Redis

from worker.events import EventStreamClosedError
from worker.lease import (
    LeaseLostError,
    RunAlreadyLeasedError,
    StaleFenceError,
    StaleVersionError,
)
from worker.loop import AgentRunner
from worker.recovery import DEFAULT_MAX_TAKEOVERS, StalledRunRecovery, scan_tenants
from worker.tool_runner import log_event

_RECORD_TOKENS_SCRIPT = """
local total = redis.call('INCRBY', KEYS[1], tonumber(ARGV[1]))
if total == tonumber(ARGV[1]) then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
end
return total
"""


# Leaving the queue and becoming in-flight is one step, so a worker that dies
# right after claiming cannot lose the run.
_CLAIM_QUEUED_SCRIPT = """
if redis.call('XDEL', KEYS[1], ARGV[1]) == 0 then
    return 0
end
redis.call('ZADD', KEYS[2], tonumber(ARGV[3]), ARGV[2])
return 1
"""

# Another worker, or a cancel, got to the run first. It is no longer ours to run.
_LOST_RUN_ERRORS = (
    EventStreamClosedError,
    LeaseLostError,
    RunAlreadyLeasedError,
    StaleFenceError,
    StaleVersionError,
)


async def record_token_quota(
    redis: Redis,
    org_id: str,
    tenant_id: str,
    tokens: int,
    *,
    now: datetime | None = None,
) -> None:
    """Record LLM token usage against the tenant's hourly quota window."""
    if tokens <= 0:
        return
    hour = (now or utc_now()).strftime("%Y%m%d%H")
    quota_key = keys.quota_key(org_id, tenant_id, f"tokens_{hour}")
    await redis.eval(  # type: ignore[misc]
        _RECORD_TOKENS_SCRIPT, 1, quota_key, str(tokens), "3660"
    )


class RoundRobinScheduler:
    """Claims queued runs across per-tenant streams in fair round-robin order."""

    def __init__(
        self,
        redis: Redis,
        runner: AgentRunner,
        *,
        worker_id: str = "worker-1",
        lease_ttl_ms: int = 30000,
        default_prompt: str = "Execute run",
        max_takeovers: int = DEFAULT_MAX_TAKEOVERS,
        sweep_interval_s: float = 5.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.redis = redis
        self.runner = runner
        self.worker_id = worker_id
        self.lease_ttl_ms = lease_ttl_ms
        self.default_prompt = default_prompt
        self.sweep_interval_s = sweep_interval_s
        self.clock = clock
        self.recovery = StalledRunRecovery(
            redis,
            runner.leases,
            runner.lifecycle,
            worker_id=worker_id,
            max_takeovers=max_takeovers,
            clock=clock,
        )
        self._next_sweep_at = 0.0
        self._last_tenant: tuple[str, str] | None = None

    async def discover_tenants(self) -> list[tuple[str, str]]:
        """Return sorted (org_id, tenant_id) pairs that have non-empty run queues."""
        tenants = await scan_tenants(self.redis, keys.tenant_queue_scan_pattern())
        return [t for t in tenants if await self.redis.xlen(keys.tenant_queue_key(*t))]

    async def claim_next(self) -> tuple[str, str, str] | None:
        """Claim a queued (org_id, tenant_id, run_id), round-robin across tenants."""
        tenants = await self.discover_tenants()
        if not tenants:
            return None

        start = (
            0
            if self._last_tenant is None
            else bisect_right(tenants, self._last_tenant) % len(tenants)
        )
        for offset in range(len(tenants)):
            idx = (start + offset) % len(tenants)
            org_id, tenant_id = tenants[idx]
            qkey = keys.tenant_queue_key(org_id, tenant_id)
            entries = await self.redis.xrange(qkey, min="-", max="+", count=1)
            if not entries:
                continue
            entry_id, fields = entries[0]
            if entry_id is None or not fields or "run_id" not in fields:
                continue
            run_id = str(fields["run_id"])
            # Recovery ignores the run until its first lease could have expired.
            stalled_after_ms = int(self.clock() * 1000) + self.lease_ttl_ms
            claimed = cast(
                int,
                await self.redis.eval(  # type: ignore[misc]
                    _CLAIM_QUEUED_SCRIPT,
                    2,
                    qkey,
                    keys.tenant_inflight_key(org_id, tenant_id),
                    str(entry_id),
                    run_id,
                    str(stalled_after_ms),
                ),
            )
            if claimed:
                self._last_tenant = (org_id, tenant_id)
                return org_id, tenant_id, run_id
        return None

    async def _resolve_prompt(self, org_id: str, tenant_id: str, run_id: str) -> str:
        raw_state = await self.redis.hget(  # type: ignore[misc]
            keys.run_key(org_id, tenant_id, run_id), "state"
        )
        if raw_state is None:
            return self.default_prompt
        persisted = RunState.model_validate_json(raw_state)
        return persisted.prompt if persisted.prompt is not None else self.default_prompt

    async def run_once(self) -> tuple[str, RunState] | None:
        """Claim and execute a single queued run, returning (tenant_id, state)."""
        if self.clock() >= self._next_sweep_at:
            self._next_sweep_at = self.clock() + self.sweep_interval_s
            await self.recovery.sweep()
        while (claimed := await self.claim_next()) is not None:
            org_id, tenant_id, run_id = claimed
            prompt = await self._resolve_prompt(org_id, tenant_id, run_id)
            try:
                state = await self.runner.run(
                    org_id,
                    tenant_id,
                    run_id,
                    worker_id=self.worker_id,
                    prompt=prompt,
                    lease_ttl_ms=self.lease_ttl_ms,
                )
            except _LOST_RUN_ERRORS as exc:
                log_event(
                    "run.abandoned",
                    run_id=run_id,
                    org_id=org_id,
                    tenant_id=tenant_id,
                    reason=type(exc).__name__,
                )
                continue
            await self.redis.zrem(keys.tenant_inflight_key(org_id, tenant_id), run_id)
            return tenant_id, state
        return None

    async def drain(self, *, max_runs: int | None = None) -> list[tuple[str, RunState]]:
        """Drain queued runs in round-robin order until empty or max_runs."""
        results: list[tuple[str, RunState]] = []
        while max_runs is None or len(results) < max_runs:
            item = await self.run_once()
            if item is None:
                break
            results.append(item)
        return results

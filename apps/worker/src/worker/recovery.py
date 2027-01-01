"""Finds runs whose worker died and puts them back on their tenant's queue."""

import time
from collections.abc import Callable
from contextlib import suppress
from typing import cast

from contracts import HaltReason, RunStatus, keys
from redis.asyncio import Redis

from worker.events import EventStreamClosedError
from worker.lease import (
    LeaseManager,
    RunNotFoundError,
    StaleFenceError,
    StaleVersionError,
)
from worker.lifecycle import RunLifecycle, is_terminal
from worker.tool_runner import log_event

DEFAULT_MAX_TAKEOVERS = 3
_SWEEP_BATCH = 100

# Atomic, so of several workers sweeping at once only one re-queues the run.
_REQUEUE_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 1 then
    return -1
end
if not redis.call('ZSCORE', KEYS[2], ARGV[1]) then
    return -1
end
local takeovers = tonumber(redis.call('HGET', KEYS[3], 'takeovers') or '0')
if takeovers >= tonumber(ARGV[2]) then
    return 0
end
redis.call('ZREM', KEYS[2], ARGV[1])
redis.call('XADD', KEYS[4], '*', 'run_id', ARGV[1])
return redis.call('HINCRBY', KEYS[3], 'takeovers', 1)
"""


async def scan_tenants(redis: Redis, pattern: str) -> list[tuple[str, str]]:
    """Return sorted (org_id, tenant_id) pairs owning a key that matches a pattern."""
    tenants: set[tuple[str, str]] = set()
    async for raw_key in redis.scan_iter(match=pattern):
        # A key this platform did not write must not stop every tenant's runs.
        with suppress(ValueError):
            tenants.add(keys.parse_tenant_scope(str(raw_key)))
    return sorted(tenants)


class StalledRunRecovery:
    """Re-queues claimed runs that no longer hold a lease, up to a limit."""

    def __init__(
        self,
        redis: Redis,
        leases: LeaseManager,
        lifecycle: RunLifecycle,
        *,
        worker_id: str,
        max_takeovers: int = DEFAULT_MAX_TAKEOVERS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.redis = redis
        self.leases = leases
        self.lifecycle = lifecycle
        self.worker_id = worker_id
        self.max_takeovers = max_takeovers
        self.clock = clock

    async def sweep(self) -> None:
        now_ms = int(self.clock() * 1000)
        pattern = keys.tenant_inflight_scan_pattern()
        for org_id, tenant_id in await scan_tenants(self.redis, pattern):
            run_ids = await self.redis.zrangebyscore(
                keys.tenant_inflight_key(org_id, tenant_id),
                "-inf",
                now_ms,
                start=0,
                num=_SWEEP_BATCH,
            )
            for run_id in run_ids:
                await self._recover(org_id, tenant_id, str(run_id))

    async def _recover(self, org_id: str, tenant_id: str, run_id: str) -> None:
        if await self.redis.exists(keys.lease_key(org_id, tenant_id, run_id)):
            return
        try:
            state = await self.leases.get_run(org_id, tenant_id, run_id)
        except RunNotFoundError:
            await self._forget(org_id, tenant_id, run_id)
            return
        if is_terminal(state):
            await self._finish(org_id, tenant_id, run_id)
            return

        takeovers = cast(
            int,
            await self.redis.eval(  # type: ignore[misc]
                _REQUEUE_SCRIPT,
                4,
                keys.lease_key(org_id, tenant_id, run_id),
                keys.tenant_inflight_key(org_id, tenant_id),
                keys.run_key(org_id, tenant_id, run_id),
                keys.tenant_queue_key(org_id, tenant_id),
                run_id,
                str(self.max_takeovers),
            ),
        )
        if takeovers > 0:
            log_event(
                "run.requeued",
                run_id=run_id,
                org_id=org_id,
                tenant_id=tenant_id,
                takeover=takeovers,
                max_takeovers=self.max_takeovers,
            )
        elif takeovers == 0:
            await self._finish(org_id, tenant_id, run_id)

    async def _finish(self, org_id: str, tenant_id: str, run_id: str) -> None:
        """Fail a run that is out of takeovers, or complete a finished run's log."""
        lease = await self.leases.claim_run(
            org_id, tenant_id, run_id, worker_id=self.worker_id
        )
        if lease is None:
            return
        try:
            state = await self.leases.get_run(org_id, tenant_id, run_id)
            if is_terminal(state):
                await self.lifecycle.close_log(state)
            else:
                log_event(
                    "run.takeovers_exhausted",
                    run_id=run_id,
                    org_id=org_id,
                    tenant_id=tenant_id,
                )
                await self.lifecycle.halt(
                    lease, state, HaltReason.ERROR, status=RunStatus.FAILED
                )
            await self._forget(org_id, tenant_id, run_id)
        except (EventStreamClosedError, StaleFenceError, StaleVersionError) as exc:
            # A cancel got there first. The next sweep sees the run's final state.
            log_event(
                "run.recovery_skipped",
                run_id=run_id,
                org_id=org_id,
                tenant_id=tenant_id,
                reason=type(exc).__name__,
            )
        finally:
            await self.leases.release_lease(lease)

    async def _forget(self, org_id: str, tenant_id: str, run_id: str) -> None:
        await self.redis.zrem(keys.tenant_inflight_key(org_id, tenant_id), run_id)

"""Distributed run leases and Chubby-style monotonic fencing tokens."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import cast

from contracts import RunState, keys
from contracts._types import ContractModel, SafeId, utc_now
from pydantic import PositiveInt, TypeAdapter, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

_SAFE_ID = TypeAdapter(SafeId)

_CLAIM_SCRIPT = """
local acquired = redis.call('SET', KEYS[1], ARGV[1], 'NX', 'PX', tonumber(ARGV[2]))
if not acquired then
    return 0
end
return redis.call('INCR', KEYS[2])
"""

_RENEW_SCRIPT = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then
    return 0
end
return redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]))
"""

_RELEASE_SCRIPT = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then
    return 0
end
return redis.call('DEL', KEYS[1])
"""

_FENCED_CAS_SCRIPT = """
local stored_fence = tonumber(redis.call('GET', KEYS[2]) or '0')
if tonumber(ARGV[1]) < stored_fence then
    return -2
end
local current = redis.call('HGET', KEYS[1], 'version')
if not current then
    return -1
end
if tonumber(current) ~= tonumber(ARGV[2]) then
    return 0
end
redis.call('HSET', KEYS[1], 'state', ARGV[3], 'version', ARGV[4], 'fence', ARGV[1])
return 1
"""


class RunNotFoundError(Exception):
    """Raised when a run does not exist or belongs to another tenant or organization."""


class StaleFenceError(Exception):
    """Raised when a worker attempts a state write with a superseded fence token."""


class StaleVersionError(Exception):
    """Raised when a state write's expected version does not match Redis."""


class LeaseLostError(Exception):
    """Raised when a worker finds that its lease on a run has expired."""


class RunAlreadyLeasedError(RuntimeError):
    """Raised when another worker holds the run's lease."""


class Lease(ContractModel):
    org_id: SafeId
    tenant_id: SafeId
    run_id: SafeId
    worker_id: SafeId
    fence_token: PositiveInt
    ttl_ms: PositiveInt


def _valid_run_id(run_id: str) -> str:
    try:
        return _SAFE_ID.validate_python(run_id)
    except ValidationError as exc:
        raise RunNotFoundError(run_id) from exc


class LeaseManager:
    """Manages Redis run leases, heartbeats, and fenced CAS state writes."""

    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def claim_run(
        self,
        org_id: str,
        tenant_id: str,
        run_id: str,
        *,
        worker_id: str,
        ttl_ms: int = 30000,
    ) -> Lease | None:
        fence_token = cast(
            int,
            await self.redis.eval(  # type: ignore[misc]
                _CLAIM_SCRIPT,
                2,
                keys.lease_key(org_id, tenant_id, run_id),
                keys.fence_key(org_id, tenant_id, run_id),
                worker_id,
                str(ttl_ms),
            ),
        )
        if not fence_token:
            return None
        return Lease(
            org_id=org_id,
            tenant_id=tenant_id,
            run_id=run_id,
            worker_id=worker_id,
            fence_token=int(fence_token),
            ttl_ms=ttl_ms,
        )

    async def renew_lease(self, lease: Lease, ttl_ms: int | None = None) -> bool:
        target_ttl = lease.ttl_ms if ttl_ms is None else ttl_ms
        renewed = cast(
            int,
            await self.redis.eval(  # type: ignore[misc]
                _RENEW_SCRIPT,
                1,
                keys.lease_key(lease.org_id, lease.tenant_id, lease.run_id),
                lease.worker_id,
                str(target_ttl),
            ),
        )
        return bool(renewed)

    @asynccontextmanager
    async def keep_alive(self, lease: Lease) -> AsyncIterator[None]:
        """Renew the lease in the background, so slow steps do not look stalled."""

        async def beat() -> None:
            renewed = True
            while renewed:
                await asyncio.sleep(lease.ttl_ms / 3000)
                try:
                    renewed = await self.renew_lease(lease)
                except RedisError:
                    continue  # If Redis stays away, the lease expires on its own.

        task = asyncio.create_task(beat())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def release_lease(self, lease: Lease) -> bool:
        released = cast(
            int,
            await self.redis.eval(  # type: ignore[misc]
                _RELEASE_SCRIPT,
                1,
                keys.lease_key(lease.org_id, lease.tenant_id, lease.run_id),
                lease.worker_id,
            ),
        )
        return bool(released)

    async def get_run(self, org_id: str, tenant_id: str, run_id: str) -> RunState:
        safe_run_id = _valid_run_id(run_id)
        raw = await self.redis.hget(  # type: ignore[misc]
            keys.run_key(org_id, tenant_id, safe_run_id), "state"
        )
        if raw is None:
            raise RunNotFoundError(safe_run_id)
        return RunState.model_validate_json(raw)

    async def write_state_fenced(
        self,
        lease: Lease,
        *,
        expected_version: int,
        updater: Callable[[RunState], RunState],
    ) -> RunState:
        stored_fence_raw = await self.redis.get(
            keys.fence_key(lease.org_id, lease.tenant_id, lease.run_id)
        )
        stored_fence = int(stored_fence_raw) if stored_fence_raw is not None else 0
        if lease.fence_token < stored_fence:
            raise StaleFenceError(
                f"fence {lease.fence_token} < stored fence {stored_fence}"
            )

        current = await self.get_run(lease.org_id, lease.tenant_id, lease.run_id)
        if current.version != expected_version:
            raise StaleVersionError(
                f"expected version {expected_version}, found {current.version}"
            )

        updated = updater(current).model_copy(
            update={"version": expected_version + 1, "updated_at": utc_now()}
        )
        next_state = RunState.model_validate(updated.model_dump())

        result = cast(
            int,
            await self.redis.eval(  # type: ignore[misc]
                _FENCED_CAS_SCRIPT,
                2,
                keys.run_key(lease.org_id, lease.tenant_id, lease.run_id),
                keys.fence_key(lease.org_id, lease.tenant_id, lease.run_id),
                str(lease.fence_token),
                str(expected_version),
                next_state.model_dump_json(),
                str(next_state.version),
            ),
        )
        if result == -2:
            raise StaleFenceError(f"stale fence token {lease.fence_token}")
        if result == -1:
            raise RunNotFoundError(lease.run_id)
        if result == 0:
            raise StaleVersionError(f"concurrent modification on run {lease.run_id}")
        return next_state

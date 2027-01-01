"""Redis-backed RunStore with Lua compare-and-set optimistic concurrency."""

import hashlib
import time
from collections.abc import Callable
from typing import cast
from uuid import uuid4

from contracts import HaltReason, RunConfig, RunState, RunStatus, keys
from contracts._types import ContractModel, SafeId, utc_now
from pydantic import TypeAdapter, ValidationError
from redis.asyncio import Redis

_SAFE_ID = TypeAdapter(SafeId)

_CREATE_RUN_SCRIPT = """
if ARGV[1] ~= '' then
    local existing = redis.call('GET', KEYS[4])
    if existing then
        return existing
    end
end
redis.call('HSET', KEYS[1], 'state', ARGV[3], 'version', '0')
if ARGV[5] ~= '' then
    redis.call('HSET', KEYS[1], 'run_token_jti', ARGV[5])
end
redis.call('ZADD', KEYS[2], tonumber(ARGV[4]), ARGV[2])
redis.call('XADD', KEYS[3], '*', 'run_id', ARGV[2])
if ARGV[1] ~= '' then
    redis.call('SET', KEYS[4], ARGV[2], 'EX', 86400)
end
return ''
"""

_CAS_SCRIPT = """
local current = redis.call('HGET', KEYS[1], 'version')
if not current then
    return -1
end
if tonumber(current) ~= tonumber(ARGV[1]) then
    return 0
end
redis.call('HSET', KEYS[1], 'state', ARGV[2], 'version', ARGV[3])
return 1
"""


class RunNotFoundError(Exception):
    """Raised when a run does not exist or belongs to another tenant or organization."""


class StaleVersionError(Exception):
    """Raised when a CAS write loses a race against a newer version."""


class RunTerminalError(Exception):
    """Raised when attempting to cancel a run already in a terminal non-cancelled state."""


_TERMINAL_STATUSES = frozenset(
    {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.HALTED}
)


class RunListPage(ContractModel):
    items: list[RunState]
    next_cursor: str | None = None


def _valid_run_id(run_id: str) -> str:
    try:
        return _SAFE_ID.validate_python(run_id)
    except ValidationError as exc:
        raise RunNotFoundError(run_id) from exc


class RunStore:
    """Tenant-scoped run persistence and atomic CAS transitions."""

    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def create_run(
        self,
        org_id: str,
        tenant_id: str,
        config: RunConfig,
        idempotency_header: str | None = None,
        prompt: str | None = None,
        run_token_jti: str | None = None,
    ) -> tuple[RunState, bool]:
        run_id = f"run_{uuid4().hex[:24]}"
        has_idem = "1" if idempotency_header is not None else ""
        script_keys = [
            keys.run_key(org_id, tenant_id, run_id),
            keys.tenant_runs_key(org_id, tenant_id),
            keys.tenant_queue_key(org_id, tenant_id),
        ]
        if idempotency_header is not None:
            digest = hashlib.sha256(
                f"POST:/v1/runs:{idempotency_header}".encode()
            ).hexdigest()
            # Left out when unused: an empty key has no hash tag, so Cluster rejects it.
            script_keys.append(keys.idempotency_key(org_id, tenant_id, digest))

        now = utc_now()
        state = RunState(
            run_id=run_id,
            org_id=org_id,
            tenant_id=tenant_id,
            prompt=prompt,
            status=RunStatus.QUEUED,
            version=0,
            config=config,
            created_at=now,
            updated_at=now,
        )
        existing_id = cast(
            str,
            await self.redis.eval(  # type: ignore[misc]
                _CREATE_RUN_SCRIPT,
                len(script_keys),
                *script_keys,
                has_idem,
                run_id,
                state.model_dump_json(),
                str(time.time_ns()),
                run_token_jti or "",
            ),
        )
        if existing_id:
            return await self.get_run(org_id, tenant_id, str(existing_id)), False
        return state, True

    async def find_idempotent_run(
        self, org_id: str, tenant_id: str, idempotency_header: str
    ) -> RunState | None:
        digest = hashlib.sha256(
            f"POST:/v1/runs:{idempotency_header}".encode()
        ).hexdigest()
        existing_id = await self.redis.get(
            keys.idempotency_key(org_id, tenant_id, digest)
        )
        if not existing_id:
            return None
        return await self.get_run(org_id, tenant_id, str(existing_id))

    async def get_run(self, org_id: str, tenant_id: str, run_id: str) -> RunState:
        safe_run_id = _valid_run_id(run_id)
        raw = await self.redis.hget(  # type: ignore[misc]
            keys.run_key(org_id, tenant_id, safe_run_id), "state"
        )
        if raw is None:
            raise RunNotFoundError(safe_run_id)
        return RunState.model_validate_json(raw)

    async def get_run_token_jti(
        self, org_id: str, tenant_id: str, run_id: str
    ) -> str | None:
        """Return the id of the run's only valid run token, or None if it has none."""
        jti = await self.redis.hget(  # type: ignore[misc]
            keys.run_key(org_id, tenant_id, _valid_run_id(run_id)), "run_token_jti"
        )
        return None if jti is None else str(jti)

    async def list_runs(
        self,
        org_id: str,
        tenant_id: str,
        cursor: str | None = None,
        limit: int = 20,
    ) -> RunListPage:
        start = 0
        if cursor is not None and cursor != "":
            start = int(cursor)
            if start < 0:
                raise ValueError("cursor must be non-negative")

        run_ids = await self.redis.zrevrange(
            keys.tenant_runs_key(org_id, tenant_id), start, start + limit
        )
        has_more = len(run_ids) > limit
        page_ids = run_ids[:limit]

        items: list[RunState] = []
        for rid in page_ids:
            items.append(await self.get_run(org_id, tenant_id, str(rid)))

        next_cursor = str(start + limit) if has_more else None
        return RunListPage(items=items, next_cursor=next_cursor)

    async def update_run_cas(
        self,
        org_id: str,
        tenant_id: str,
        run_id: str,
        expected_version: int,
        updater: Callable[[RunState], RunState],
    ) -> RunState:
        current = await self.get_run(org_id, tenant_id, run_id)
        if current.version != expected_version:
            raise StaleVersionError(
                f"expected version {expected_version}, found {current.version}"
            )

        raw_updated = updater(current)
        if raw_updated is current:
            return current

        updated = raw_updated.model_copy(
            update={"version": expected_version + 1, "updated_at": utc_now()}
        )
        next_state = RunState.model_validate(updated.model_dump())

        result = cast(
            int,
            await self.redis.eval(  # type: ignore[misc]
                _CAS_SCRIPT,
                1,
                keys.run_key(org_id, tenant_id, run_id),
                str(expected_version),
                next_state.model_dump_json(),
                str(next_state.version),
            ),
        )
        if result == -1:
            raise RunNotFoundError(run_id)
        if result == 0:
            raise StaleVersionError(f"concurrent modification on run {run_id}")
        return next_state

    async def cancel_run_with_status(
        self,
        org_id: str,
        tenant_id: str,
        run_id: str,
        expected_version: int | None = None,
    ) -> tuple[RunState, bool]:
        if expected_version is None:
            current = await self.get_run(org_id, tenant_id, run_id)
            expected_version = current.version

        changed = False

        def _cancel_updater(s: RunState) -> RunState:
            nonlocal changed
            if s.status is RunStatus.CANCELLED:
                changed = False
                return s
            if s.status in _TERMINAL_STATUSES:
                raise RunTerminalError(f"run {s.run_id} is already {s.status.value}")
            changed = True
            return s.model_copy(
                update={
                    "status": RunStatus.CANCELLED,
                    "halt_reason": HaltReason.CANCELLED,
                }
            )

        state = await self.update_run_cas(
            org_id,
            tenant_id,
            run_id,
            expected_version=expected_version,
            updater=_cancel_updater,
        )
        return state, changed

    async def cancel_run(
        self,
        org_id: str,
        tenant_id: str,
        run_id: str,
        expected_version: int | None = None,
    ) -> RunState:
        state, _ = await self.cancel_run_with_status(
            org_id, tenant_id, run_id, expected_version=expected_version
        )
        return state

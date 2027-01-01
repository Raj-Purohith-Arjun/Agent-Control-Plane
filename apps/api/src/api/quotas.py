"""Per-tenant hourly run and token quota enforcement."""

from datetime import datetime
from typing import cast

from contracts import keys
from contracts._types import ContractModel, utc_now
from redis.asyncio import Redis

_CONSUME_RUN_SCRIPT = """
local tokens = tonumber(redis.call('GET', KEYS[2]) or '0')
if tokens >= tonumber(ARGV[2]) then
    return 2
end
local runs = tonumber(redis.call('GET', KEYS[1]) or '0')
if runs >= tonumber(ARGV[1]) then
    return 1
end
local new_runs = redis.call('INCR', KEYS[1])
if new_runs == 1 then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]))
end
return 0
"""

_REFUND_RUN_SCRIPT = """
local runs = tonumber(redis.call('GET', KEYS[1]) or '0')
if runs > 0 then
    return redis.call('DECR', KEYS[1])
end
return 0
"""


class QuotaLimits(ContractModel):
    max_runs_per_hour: int = 100
    max_tokens_per_hour: int = 100_000


class QuotaExceededError(Exception):
    """Raised when a tenant exceeds an hourly run or token quota."""

    def __init__(self, reason: str, retry_after: int) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after = max(1, retry_after)


def current_hour_stamp(now: datetime | None = None) -> str:
    """Return a SafeId-compatible UTC hour stamp (YYYYMMDDHH)."""
    return (now or utc_now()).strftime("%Y%m%d%H")


def runs_window(now: datetime | None = None) -> str:
    """Return the SafeId-compatible runs quota window name."""
    return f"runs_{current_hour_stamp(now)}"


def tokens_window(now: datetime | None = None) -> str:
    """Return the SafeId-compatible tokens quota window name."""
    return f"tokens_{current_hour_stamp(now)}"


def seconds_until_next_hour(now: datetime | None = None) -> int:
    """Return whole seconds remaining in the current UTC hour (>= 1)."""
    dt = now or utc_now()
    remaining = 3600 - (dt.minute * 60 + dt.second)
    return max(1, remaining)


class QuotaEnforcer:
    """Atomic Redis-backed per-tenant hourly quota enforcer."""

    def __init__(self, redis: Redis, limits: QuotaLimits | None = None) -> None:
        self.redis = redis
        self.limits = limits or QuotaLimits()

    async def check_and_consume_run(
        self, org_id: str, tenant_id: str, *, now: datetime | None = None
    ) -> None:
        """Check token + run quotas and atomically increment runs-per-hour."""
        dt = now or utc_now()
        runs_key = keys.quota_key(org_id, tenant_id, runs_window(dt))
        tokens_key = keys.quota_key(org_id, tenant_id, tokens_window(dt))
        retry_after = seconds_until_next_hour(dt)
        ttl_seconds = retry_after + 60

        result = cast(
            int,
            await self.redis.eval(  # type: ignore[misc]
                _CONSUME_RUN_SCRIPT,
                2,
                runs_key,
                tokens_key,
                str(self.limits.max_runs_per_hour),
                str(self.limits.max_tokens_per_hour),
                str(ttl_seconds),
            ),
        )
        if result == 2:
            raise QuotaExceededError("hourly token quota exceeded", retry_after)
        if result == 1:
            raise QuotaExceededError("hourly run quota exceeded", retry_after)

    async def refund_run(
        self, org_id: str, tenant_id: str, *, now: datetime | None = None
    ) -> None:
        """Decrement runs-per-hour after a concurrent idempotent replay."""
        runs_key = keys.quota_key(org_id, tenant_id, runs_window(now))
        await self.redis.eval(_REFUND_RUN_SCRIPT, 1, runs_key)  # type: ignore[misc]

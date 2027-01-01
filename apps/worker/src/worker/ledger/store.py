"""Atomic budget reservations at organization, customer and run level (ADR 0008)."""

from datetime import UTC, datetime
from typing import Annotated, Literal, cast

from contracts import keys
from contracts._types import ContractModel, SafeId, utc_now
from pydantic import Field, PositiveInt, TypeAdapter
from redis.asyncio import Redis

ReserveAnswer = Literal["ok", "org", "customer", "run"]
SettleAnswer = Literal["settled", "gone"]

# One billion dollars. Lua numbers are doubles, which are exact only up to 2^53.
MAX_AMOUNT_MICROS = 10**15
_MICROS: TypeAdapter[int] = TypeAdapter(
    Annotated[int, Field(strict=True, ge=0, le=MAX_AMOUNT_MICROS)]
)
_POSITIVE = TypeAdapter(PositiveInt)

# Both scripts take KEYS: organization, customer and run budget, reservation, expiry set.
_RESERVE_SCRIPT = """
if redis.call('EXISTS', KEYS[4]) == 1 then
    return 'ok'
end
local amount = tonumber(ARGV[1])
local levels = {'org', 'customer', 'run'}
for i = 1, 3 do
    local budget = redis.call('HMGET', KEYS[i], 'limit', 'spent', 'reserved')
    if budget[1] then
        local used = tonumber(budget[2] or '0') + tonumber(budget[3] or '0')
        if used + amount > tonumber(budget[1]) then
            return levels[i]
        end
    end
end
for i = 1, 3 do
    redis.call('HINCRBY', KEYS[i], 'reserved', ARGV[1])
end
redis.call('HSET', KEYS[4], 'amount', ARGV[1], 'org_budget', KEYS[1],
    'customer_budget', KEYS[2], 'run_budget', KEYS[3], 'expires_at_ms', ARGV[2])
redis.call('ZADD', KEYS[5], ARGV[2], ARGV[3])
return 'ok'
"""

# The caller read the budget keys from the reservation before this runs. If they no
# longer match, that reservation is gone and its id was reused.
_SETTLE_SCRIPT = """
local res = redis.call('HMGET', KEYS[4], 'amount', 'org_budget', 'customer_budget',
    'run_budget')
if not res[1] or res[2] ~= KEYS[1] or res[3] ~= KEYS[2] or res[4] ~= KEYS[3] then
    return 'gone'
end
local release = string.format('%.0f', 0 - tonumber(res[1]))
for i = 1, 3 do
    redis.call('HINCRBY', KEYS[i], 'reserved', release)
    redis.call('HINCRBY', KEYS[i], 'spent', ARGV[1])
end
redis.call('DEL', KEYS[4])
redis.call('ZREM', KEYS[5], ARGV[2])
return 'settled'
"""


class BudgetScope(ContractModel):
    """The run that spends, and the customer and organization it belongs to."""

    org_id: SafeId
    tenant_id: SafeId
    run_id: SafeId


class Reservation(ContractModel):
    """Money held for one call. It remembers its budget keys, so its month is fixed."""

    amount: int
    org_budget: str
    customer_budget: str
    run_budget: str
    expires_at_ms: int


class BudgetLedger:
    """Reserves and settles micro-dollars. `res_id` must name exactly one call."""

    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def reserve(
        self,
        scope: BudgetScope,
        res_id: str,
        amount_micros: int,
        ttl_ms: int,
        *,
        now: datetime | None = None,
    ) -> ReserveAnswer:
        """Hold money at all three levels, or return the level that refused."""
        amount = _MICROS.validate_python(amount_micros)
        at = (now or utc_now()).astimezone(UTC)
        month = at.strftime("%Y-%m")
        expires_at_ms = int(at.timestamp() * 1000) + _POSITIVE.validate_python(ttl_ms)
        org_id, tenant_id = scope.org_id, scope.tenant_id
        answer = await self.redis.eval(  # type: ignore[misc]
            _RESERVE_SCRIPT,
            5,
            keys.org_budget_key(org_id, month),
            keys.tenant_budget_key(org_id, tenant_id, month),
            keys.run_budget_key(org_id, tenant_id, scope.run_id),
            keys.reservation_key(org_id, res_id),
            keys.reservation_expiry_key(org_id),
            str(amount),
            str(expires_at_ms),
            res_id,
        )
        return cast(ReserveAnswer, answer)

    async def settle(
        self, org_id: str, res_id: str, actual_micros: int
    ) -> SettleAnswer:
        """Replace a reservation with what the call cost, even if that is more."""
        actual = _MICROS.validate_python(actual_micros)
        held = await self._read(org_id, res_id)
        if held is None:
            return "gone"
        return await self._settle(org_id, res_id, held, actual)

    async def sweep_expired(self, org_id: str, now_ms: int, limit: int = 100) -> int:
        """Settle expired reservations at their full amount; return how many.

        Nobody reported what these calls spent, so the ledger assumes the most.
        """
        expired = cast(
            list[str],
            await self.redis.zrangebyscore(
                keys.reservation_expiry_key(org_id), "-inf", now_ms, start=0, num=limit
            ),
        )
        settled = 0
        for res_id in expired:
            held = await self._read(org_id, res_id)
            if held is not None:
                answer = await self._settle(org_id, res_id, held, held.amount)
                settled += answer == "settled"
        return settled

    async def _read(self, org_id: str, res_id: str) -> Reservation | None:
        raw = await self.redis.hgetall(  # type: ignore[misc]
            keys.reservation_key(org_id, res_id)
        )
        return Reservation.model_validate(raw) if raw else None

    async def _settle(
        self, org_id: str, res_id: str, held: Reservation, actual: int
    ) -> SettleAnswer:
        answer = await self.redis.eval(  # type: ignore[misc]
            _SETTLE_SCRIPT,
            5,
            held.org_budget,
            held.customer_budget,
            held.run_budget,
            keys.reservation_key(org_id, res_id),
            keys.reservation_expiry_key(org_id),
            str(actual),
            res_id,
        )
        return cast(SettleAnswer, answer)

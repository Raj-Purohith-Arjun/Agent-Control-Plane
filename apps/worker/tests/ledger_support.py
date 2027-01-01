"""Shared helpers for the budget ledger tests."""

from datetime import UTC, datetime

from contracts import keys
from redis.asyncio import Redis
from worker.ledger import BudgetScope

NOW = datetime(2027, 1, 15, 12, 0, tzinfo=UTC)
NOW_MS = int(NOW.timestamp() * 1000)
TTL_MS = 60_000
SCOPE = BudgetScope(org_id="north", tenant_id="acme", run_id="run_1")
LEVELS = ("org", "customer", "run")


def budget_keys(scope: BudgetScope = SCOPE, month: str = "2027-01") -> dict[str, str]:
    org_id, tenant_id = scope.org_id, scope.tenant_id
    return {
        "org": keys.org_budget_key(org_id, month),
        "customer": keys.tenant_budget_key(org_id, tenant_id, month),
        "run": keys.run_budget_key(org_id, tenant_id, scope.run_id),
    }


async def set_limits(
    redis: Redis, limits: dict[str, int], scope: BudgetScope = SCOPE
) -> None:
    for level, limit in limits.items():
        await redis.hset(budget_keys(scope)[level], "limit", str(limit))  # type: ignore[misc]


async def spent_reserved(redis: Redis, key: str) -> tuple[int, int]:
    spent, reserved = await redis.hmget(key, ["spent", "reserved"])  # type: ignore[misc]
    return int(spent or 0), int(reserved or 0)


async def counters(
    redis: Redis, scope: BudgetScope = SCOPE, month: str = "2027-01"
) -> dict[str, tuple[int, int]]:
    """Return (spent, reserved) at each level."""
    found = budget_keys(scope, month)
    return {level: await spent_reserved(redis, key) for level, key in found.items()}


def everywhere(spent: int, reserved: int) -> dict[str, tuple[int, int]]:
    return dict.fromkeys(LEVELS, (spent, reserved))


async def dump(redis: Redis) -> dict[str, object]:
    """Return every hash and sorted set, to prove that a call changed nothing."""
    found: dict[str, object] = {}
    for key in map(str, await redis.keys("*")):
        if await redis.type(key) == "hash":
            found[key] = await redis.hgetall(key)  # type: ignore[misc]
        else:
            found[key] = await redis.zrange(key, 0, -1, withscores=True)
    return found

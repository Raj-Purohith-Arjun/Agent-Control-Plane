"""Expired reservations stay reserved until a sweep settles them (ADR 0008)."""

import asyncio

import pytest
from contracts import keys
from ledger_support import (
    NOW,
    NOW_MS,
    SCOPE,
    TTL_MS,
    counters,
    dump,
    everywhere,
    set_limits,
)
from redis.asyncio import Redis
from redis_support import docker_missing
from worker.ledger import BudgetLedger

EXPIRED_MS = NOW_MS + TTL_MS


async def test_expired_reservation_counts_until_swept_at_its_full_amount(
    any_redis: Redis,
) -> None:
    ledger = BudgetLedger(any_redis)
    await set_limits(any_redis, {"customer": 100})
    await ledger.reserve(SCOPE, "res_1", 60, 1, now=NOW)
    await asyncio.sleep(0.01)  # Longer than its 1 ms on the real clock, too.
    assert await counters(any_redis) == everywhere(0, 60)
    assert await ledger.reserve(SCOPE, "res_2", 41, TTL_MS, now=NOW) == "customer"

    assert await ledger.sweep_expired("north", NOW_MS + 1) == 1
    assert await counters(any_redis) == everywhere(60, 0)
    assert await ledger.reserve(SCOPE, "res_2", 41, TTL_MS, now=NOW) == "customer"


async def test_sweep_leaves_live_reservations(any_redis: Redis) -> None:
    ledger = BudgetLedger(any_redis)
    await ledger.reserve(SCOPE, "res_1", 60, TTL_MS, now=NOW)
    before = await dump(any_redis)
    assert await ledger.sweep_expired("north", EXPIRED_MS - 1) == 0
    assert await ledger.sweep_expired("south", EXPIRED_MS) == 0
    assert await dump(any_redis) == before


async def test_sweep_is_idempotent(any_redis: Redis) -> None:
    ledger = BudgetLedger(any_redis)
    for number in range(3):
        await ledger.reserve(SCOPE, f"res_{number}", 10, TTL_MS, now=NOW)
    assert await ledger.sweep_expired("north", EXPIRED_MS) == 3
    after = await dump(any_redis)
    assert await ledger.sweep_expired("north", EXPIRED_MS) == 0
    assert await dump(any_redis) == after
    assert await counters(any_redis) == everywhere(30, 0)


async def test_concurrent_sweeps_settle_each_reservation_once(
    any_redis: Redis,
) -> None:
    ledger = BudgetLedger(any_redis)
    for number in range(20):
        await ledger.reserve(SCOPE, f"res_{number}", 10, TTL_MS, now=NOW)
    swept = await asyncio.gather(
        *(ledger.sweep_expired("north", EXPIRED_MS) for _ in range(4))
    )
    assert sum(swept) == 20
    assert await counters(any_redis) == everywhere(200, 0)


async def test_sweep_takes_the_oldest_up_to_its_limit(any_redis: Redis) -> None:
    ledger = BudgetLedger(any_redis)
    for number in range(5):
        await ledger.reserve(SCOPE, f"res_{number}", 10, TTL_MS + number, now=NOW)
    late = EXPIRED_MS + 100
    assert await ledger.sweep_expired("north", late, limit=2) == 2
    left = await any_redis.zrange(keys.reservation_expiry_key("north"), 0, -1)
    assert left == ["res_2", "res_3", "res_4"]
    assert await ledger.sweep_expired("north", late) == 3


async def test_late_settle_after_a_sweep_changes_nothing(any_redis: Redis) -> None:
    ledger = BudgetLedger(any_redis)
    await ledger.reserve(SCOPE, "res_1", 60, TTL_MS, now=NOW)
    await ledger.sweep_expired("north", EXPIRED_MS)
    assert await ledger.settle("north", "res_1", 5) == "gone"
    assert await counters(any_redis) == everywhere(60, 0)


def test_missing_docker_fails_in_ci_and_skips_elsewhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CI", "true")
    with pytest.raises(pytest.fail.Exception, match="must run in CI"):
        docker_missing("no daemon")
    monkeypatch.delenv("CI")
    with pytest.raises(pytest.skip.Exception, match="no daemon"):
        docker_missing("no daemon")

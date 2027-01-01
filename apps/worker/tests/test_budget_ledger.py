"""Reserve and settle (ADR 0008), on fakeredis and on a real Redis 8."""

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from contracts import keys
from ledger_support import (
    LEVELS,
    NOW,
    NOW_MS,
    SCOPE,
    TTL_MS,
    budget_keys,
    counters,
    dump,
    everywhere,
    set_limits,
    spent_reserved,
)
from pydantic import ValidationError
from redis.asyncio import Redis
from worker.ledger import BudgetLedger, BudgetScope


async def test_concurrent_reserves_never_pass_the_limit(any_redis: Redis) -> None:
    amount, room, runs = 7, 37, 4
    scopes = [
        SCOPE.model_copy(update={"run_id": f"run_{number}"}) for number in range(runs)
    ]
    # The spare 6 is less than one reservation, so exactly 37 fit.
    limits = {"org": 50 * amount, "customer": room * amount + 6, "run": 20 * amount}
    for scope in scopes:
        await set_limits(any_redis, limits, scope)
    ledger = BudgetLedger(any_redis)

    async def check_limits() -> None:
        for scope in scopes:
            for level, (spent, reserved) in (await counters(any_redis, scope)).items():
                assert spent + reserved <= limits[level], level

    async def reserve(number: int) -> str:
        answer = await ledger.reserve(
            scopes[number % runs], f"res_{number}", amount, TTL_MS, now=NOW
        )
        if number % 10 == 0:
            await check_limits()
        return answer

    answers = await asyncio.gather(*(reserve(number) for number in range(100)))

    assert answers.count("ok") == room
    assert answers.count("customer") == 100 - room
    await check_limits()
    found = await counters(any_redis)
    assert found["org"] == found["customer"] == (0, room * amount)
    by_run = [(await counters(any_redis, scope))["run"][1] for scope in scopes]
    assert sum(by_run) == room * amount


@pytest.mark.parametrize("level", LEVELS)
async def test_each_level_refuses_alone_and_changes_nothing(
    any_redis: Redis, level: str
) -> None:
    ledger = BudgetLedger(any_redis)
    await set_limits(any_redis, dict.fromkeys(LEVELS, 1_000) | {level: 100})
    assert await ledger.reserve(SCOPE, "res_1", 60, TTL_MS, now=NOW) == "ok"
    before = await dump(any_redis)

    assert await ledger.reserve(SCOPE, "res_2", 41, TTL_MS, now=NOW) == level
    assert await dump(any_redis) == before
    # Exactly reaching the limit is allowed.
    assert await ledger.reserve(SCOPE, "res_3", 40, TTL_MS, now=NOW) == "ok"


async def test_spent_money_counts_against_the_limit(any_redis: Redis) -> None:
    ledger = BudgetLedger(any_redis)
    await set_limits(any_redis, {"customer": 100})
    await ledger.reserve(SCOPE, "res_1", 90, TTL_MS, now=NOW)
    await ledger.settle("north", "res_1", 70)
    assert await ledger.reserve(SCOPE, "res_2", 31, TTL_MS, now=NOW) == "customer"
    assert await ledger.reserve(SCOPE, "res_3", 30, TTL_MS, now=NOW) == "ok"


async def test_level_without_a_limit_is_unlimited(any_redis: Redis) -> None:
    ledger = BudgetLedger(any_redis)
    assert await ledger.reserve(SCOPE, "res_1", 10**12, TTL_MS, now=NOW) == "ok"
    assert await counters(any_redis) == everywhere(0, 10**12)


async def test_limit_of_zero_refuses_every_cost(any_redis: Redis) -> None:
    await set_limits(any_redis, {"run": 0})
    ledger = BudgetLedger(any_redis)
    assert await ledger.reserve(SCOPE, "res_1", 1, TTL_MS, now=NOW) == "run"


async def test_reservation_record_matches_the_contract(any_redis: Redis) -> None:
    await BudgetLedger(any_redis).reserve(SCOPE, "res_1", 60, TTL_MS, now=NOW)
    levels = budget_keys()
    record = await any_redis.hgetall(  # type: ignore[misc]
        keys.reservation_key("north", "res_1")
    )
    assert record == {
        "amount": "60",
        "org_budget": levels["org"],
        "customer_budget": levels["customer"],
        "run_budget": levels["run"],
        "expires_at_ms": str(NOW_MS + TTL_MS),
    }
    expiry = await any_redis.zrange(
        keys.reservation_expiry_key("north"), 0, -1, withscores=True
    )
    assert [tuple(entry) for entry in expiry] == [("res_1", NOW_MS + TTL_MS)]


async def test_repeated_reserve_returns_the_first_answer_and_reserves_once(
    any_redis: Redis,
) -> None:
    ledger = BudgetLedger(any_redis)
    await set_limits(any_redis, {"org": 100})
    assert await ledger.reserve(SCOPE, "res_1", 60, TTL_MS, now=NOW) == "ok"
    before = await dump(any_redis)
    # A second 60 would not fit, so "ok" can only be the first answer.
    later = NOW + timedelta(seconds=5)
    assert await ledger.reserve(SCOPE, "res_1", 60, TTL_MS, now=later) == "ok"
    assert await dump(any_redis) == before


async def test_settle_replaces_the_reservation_with_the_actual_cost(
    any_redis: Redis,
) -> None:
    ledger = BudgetLedger(any_redis)
    await ledger.reserve(SCOPE, "res_1", 60, TTL_MS, now=NOW)
    await ledger.reserve(SCOPE, "res_2", 5, TTL_MS, now=NOW)
    assert await ledger.settle("north", "res_1", 42) == "settled"
    assert await counters(any_redis) == everywhere(42, 5)
    assert not await any_redis.exists(keys.reservation_key("north", "res_1"))
    assert await any_redis.zrange(keys.reservation_expiry_key("north"), 0, -1) == [
        "res_2"
    ]


async def test_second_settle_is_a_no_op(any_redis: Redis) -> None:
    ledger = BudgetLedger(any_redis)
    await ledger.reserve(SCOPE, "res_1", 60, TTL_MS, now=NOW)
    await ledger.settle("north", "res_1", 42)
    before = await dump(any_redis)
    assert await ledger.settle("north", "res_1", 42) == "gone"
    assert await ledger.settle("north", "res_never_made", 42) == "gone"
    assert await dump(any_redis) == before


async def test_concurrent_settles_charge_once(any_redis: Redis) -> None:
    ledger = BudgetLedger(any_redis)
    await ledger.reserve(SCOPE, "res_1", 60, TTL_MS, now=NOW)
    answers = await asyncio.gather(
        *(ledger.settle("north", "res_1", 42) for _ in range(20))
    )
    assert sorted(answers) == ["gone"] * 19 + ["settled"]
    assert await counters(any_redis) == everywhere(42, 0)


async def test_settle_above_the_estimate_records_the_actual_cost(
    any_redis: Redis,
) -> None:
    ledger = BudgetLedger(any_redis)
    await set_limits(any_redis, dict.fromkeys(LEVELS, 100))
    await ledger.reserve(SCOPE, "res_1", 100, TTL_MS, now=NOW)
    assert await ledger.settle("north", "res_1", 130) == "settled"
    assert await counters(any_redis) == everywhere(130, 0)
    assert await ledger.reserve(SCOPE, "res_2", 1, TTL_MS, now=NOW) == "org"


async def test_zero_amounts_are_valid(any_redis: Redis) -> None:
    ledger = BudgetLedger(any_redis)
    assert await ledger.reserve(SCOPE, "res_1", 0, TTL_MS, now=NOW) == "ok"
    assert await ledger.settle("north", "res_1", 0) == "settled"
    assert await counters(any_redis) == everywhere(0, 0)


async def test_reservation_settles_into_the_month_it_was_made_in(
    any_redis: Redis,
) -> None:
    ledger = BudgetLedger(any_redis)
    before_midnight = datetime(2027, 1, 31, 23, 59, 59, tzinfo=UTC)
    after_midnight = datetime(2027, 2, 1, 0, 0, 1, tzinfo=UTC)
    await ledger.reserve(SCOPE, "res_jan", 60, TTL_MS, now=before_midnight)
    # A retry after midnight must not reserve in February as well.
    await ledger.reserve(SCOPE, "res_jan", 60, TTL_MS, now=after_midnight)
    await ledger.reserve(SCOPE, "res_feb", 5, TTL_MS, now=after_midnight)
    assert await ledger.settle("north", "res_jan", 42) == "settled"

    january = await counters(any_redis, month="2027-01")
    february = await counters(any_redis, month="2027-02")
    assert january["org"] == january["customer"] == (42, 0)
    assert february["org"] == february["customer"] == (0, 5)
    assert january["run"] == (42, 5)  # A run's budget has no month.


async def test_settle_ignores_a_reused_id_from_another_month(any_redis: Redis) -> None:
    ledger = BudgetLedger(any_redis)
    february = datetime(2027, 2, 1, tzinfo=UTC)
    await ledger.reserve(SCOPE, "res_1", 60, TTL_MS, now=NOW)
    read_by_slow_worker = await ledger._read("north", "res_1")
    assert read_by_slow_worker is not None
    await ledger.settle("north", "res_1", 60)
    await ledger.reserve(SCOPE, "res_1", 5, TTL_MS, now=february)
    before = await dump(any_redis)
    assert await ledger._settle("north", "res_1", read_by_slow_worker, 42) == "gone"
    assert await dump(any_redis) == before


async def test_months_are_utc(any_redis: Redis) -> None:
    india = timezone(timedelta(hours=5, minutes=30))
    local = datetime(2027, 2, 1, 5, 0, tzinfo=india)  # 23:30 on 31 January, UTC.
    await BudgetLedger(any_redis).reserve(SCOPE, "res_1", 9, TTL_MS, now=local)
    key = keys.org_budget_key("north", "2027-01")
    assert await spent_reserved(any_redis, key) == (0, 9)


async def test_organizations_do_not_share_reservations(any_redis: Redis) -> None:
    ledger = BudgetLedger(any_redis)
    south = BudgetScope(org_id="south", tenant_id="acme", run_id="run_1")
    await ledger.reserve(SCOPE, "res_1", 60, TTL_MS, now=NOW)
    assert await ledger.settle("south", "res_1", 42) == "gone"
    assert await counters(any_redis) == everywhere(0, 60)
    assert await counters(any_redis, south) == everywhere(0, 0)


@pytest.mark.parametrize("bad", [-1, 1.5, 1.0, True, "5", 10**15 + 1])
async def test_only_whole_non_negative_micros_reach_redis(
    any_redis: Redis, bad: Any
) -> None:
    ledger = BudgetLedger(any_redis)
    with pytest.raises(ValidationError):
        await ledger.reserve(SCOPE, "res_1", bad, TTL_MS, now=NOW)
    await ledger.reserve(SCOPE, "res_2", 60, TTL_MS, now=NOW)
    with pytest.raises(ValidationError):
        await ledger.settle("north", "res_2", bad)
    assert await counters(any_redis) == everywhere(0, 60)

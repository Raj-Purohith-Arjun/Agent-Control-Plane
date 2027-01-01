import asyncio
from collections.abc import AsyncGenerator

import fakeredis.aioredis
import pytest
from contracts import RunState, RunStatus, keys
from worker.lease import (
    Lease,
    LeaseManager,
    RunNotFoundError,
    StaleFenceError,
    StaleVersionError,
)


@pytest.fixture
async def fake_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        yield redis
    finally:
        await redis.aclose()


async def _seed_run(
    redis: fakeredis.aioredis.FakeRedis, tenant_id: str, run_id: str
) -> RunState:
    state = RunState(run_id=run_id, org_id="org_1", tenant_id=tenant_id)
    await redis.hset(  # type: ignore[misc]
        keys.run_key("org_1", tenant_id, run_id),
        mapping={"state": state.model_dump_json(), "version": str(state.version)},
    )
    return state


async def test_two_workers_race_to_claim_run(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    mgr = LeaseManager(fake_redis)  # type: ignore[arg-type]

    r1, r2 = await asyncio.gather(
        mgr.claim_run("org_1", "acme", "run_1", worker_id="w1", ttl_ms=5000),
        mgr.claim_run("org_1", "acme", "run_1", worker_id="w2", ttl_ms=5000),
    )
    winners = [r for r in (r1, r2) if r is not None]
    losers = [r for r in (r1, r2) if r is None]

    assert len(winners) == 1
    assert len(losers) == 1
    assert isinstance(winners[0], Lease)
    assert winners[0].fence_token == 1


async def test_heartbeat_renews_ttl_and_refuses_after_loss(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    mgr = LeaseManager(fake_redis)  # type: ignore[arg-type]
    lease1 = await mgr.claim_run("org_1", "acme", "run_1", worker_id="w1", ttl_ms=40)
    assert lease1 is not None

    assert await mgr.renew_lease(lease1, ttl_ms=500) is True
    ttl = await fake_redis.pttl(keys.lease_key("org_1", "acme", "run_1"))
    assert ttl > 100

    # Simulate expiry and re-claim by another worker
    await fake_redis.delete(keys.lease_key("org_1", "acme", "run_1"))
    lease2 = await mgr.claim_run("org_1", "acme", "run_1", worker_id="w2", ttl_ms=500)
    assert lease2 is not None

    assert await mgr.renew_lease(lease1, ttl_ms=500) is False
    assert await mgr.release_lease(lease1) is False
    assert await fake_redis.get(keys.lease_key("org_1", "acme", "run_1")) == "w2"


async def test_expiry_makes_run_claimable_with_higher_fence_token(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    mgr = LeaseManager(fake_redis)  # type: ignore[arg-type]
    lease1 = await mgr.claim_run("org_1", "acme", "run_1", worker_id="w1", ttl_ms=30)
    assert lease1 is not None
    assert lease1.fence_token == 1

    await asyncio.sleep(0.05)

    lease2 = await mgr.claim_run("org_1", "acme", "run_1", worker_id="w2", ttl_ms=500)
    assert lease2 is not None
    assert lease2.worker_id == "w2"
    assert lease2.fence_token == 2
    assert lease2.fence_token > lease1.fence_token


async def test_stalled_worker_wakeup_rejected_by_fencing_token(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    mgr = LeaseManager(fake_redis)  # type: ignore[arg-type]
    initial = await _seed_run(fake_redis, "acme", "run_1")

    lease1 = await mgr.claim_run("org_1", "acme", "run_1", worker_id="w1", ttl_ms=30)
    assert lease1 is not None
    assert lease1.fence_token == 1

    # Worker 1 stalls; lease expires; Worker 2 claims (fence=2) without writing state yet
    await asyncio.sleep(0.05)
    lease2 = await mgr.claim_run("org_1", "acme", "run_1", worker_id="w2", ttl_ms=500)
    assert lease2 is not None
    assert lease2.fence_token == 2

    # Worker 1 wakes up and tries to write with its stale fence=1
    with pytest.raises(StaleFenceError):
        await mgr.write_state_fenced(
            lease1,
            expected_version=initial.version,
            updater=lambda s: s.model_copy(
                update={"status": RunStatus.RUNNING, "step": 1}
            ),
        )

    # State in Redis must be untouched
    raw = await fake_redis.hget(keys.run_key("org_1", "acme", "run_1"), "state")  # type: ignore[misc]
    assert raw is not None
    persisted = RunState.model_validate_json(raw)
    assert persisted.version == 0
    assert persisted.step == 0
    assert persisted.status is RunStatus.QUEUED


async def test_stale_version_and_missing_run_and_tenant_isolation(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    mgr = LeaseManager(fake_redis)  # type: ignore[arg-type]
    await _seed_run(fake_redis, "acme", "run_1")

    lease_acme = await mgr.claim_run(
        "org_1", "acme", "run_1", worker_id="w1", ttl_ms=500
    )
    lease_globex = await mgr.claim_run(
        "org_1", "globex", "run_1", worker_id="w2", ttl_ms=500
    )
    assert lease_acme is not None
    assert lease_globex is not None
    assert lease_acme.fence_token == 1
    assert lease_globex.fence_token == 1

    # Wrong version with current fence -> StaleVersionError
    with pytest.raises(StaleVersionError):
        await mgr.write_state_fenced(
            lease_acme,
            expected_version=99,
            updater=lambda s: s.model_copy(update={"step": 1}),
        )

    # Missing run for globex -> RunNotFoundError
    with pytest.raises(RunNotFoundError):
        await mgr.write_state_fenced(
            lease_globex,
            expected_version=0,
            updater=lambda s: s.model_copy(update={"step": 1}),
        )

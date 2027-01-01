import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime

import fakeredis.aioredis
import pytest
from api.app import app, get_redis
from api.auth import mint_token
from api.quotas import tokens_window
from contracts import RunStatus, keys
from httpx import ASGITransport, AsyncClient
from worker.events import WorkerEventStore
from worker.llm import LLMResponse, ScriptedLLM, StopReason, Usage
from worker.loop import AgentRunner
from worker.scheduler import RoundRobinScheduler

SECRET = "test-jwt-secret-with-at-least-32-bytes"


@pytest.fixture(autouse=True)
def _jwt_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JWT_SECRET", SECRET)


@pytest.fixture
async def fake_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)

    async def override_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
        yield redis

    app.dependency_overrides[get_redis] = override_redis
    try:
        yield redis
    finally:
        app.dependency_overrides.clear()
        await redis.aclose()


def _auth(tenant_id: str) -> dict[str, str]:
    token = mint_token(
        org_id="org_1",
        tenant_id=tenant_id,
        scopes=["runs:read", "runs:write"],
        secret=SECRET,
    )
    return {"Authorization": f"Bearer {token}"}


async def test_three_tenants_concurrent_fairness_quotas_and_isolation(
    fake_redis: fakeredis.aioredis.FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAX_RUNS_PER_HOUR", "4")
    monkeypatch.setenv("MAX_TOKENS_PER_HOUR", "10000")

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:

        async def submit(
            tenant_id: str, count: int
        ) -> list[tuple[int, str | None, str | None]]:
            async def one() -> tuple[int, str | None, str | None]:
                resp = await client.post("/v1/runs", json={}, headers=_auth(tenant_id))
                run_id = resp.json().get("run_id") if resp.status_code == 201 else None
                retry_after = resp.headers.get("Retry-After")
                return resp.status_code, run_id, retry_after

            return list(await asyncio.gather(*(one() for _ in range(count))))

        acme_res, globex_res, initech_res = await asyncio.gather(
            submit("acme", 6),
            submit("globex", 2),
            submit("initech", 2),
        )

        # 1. Per-tenant quota enforcement
        acme_ok = [r for r in acme_res if r[0] == 201]
        acme_429 = [r for r in acme_res if r[0] == 429]
        assert len(acme_ok) == 4
        assert len(acme_429) == 2
        assert all(r[2] is not None and int(r[2]) >= 1 for r in acme_429)
        assert all(r[0] == 201 for r in globex_res)
        assert all(r[0] == 201 for r in initech_res)

        # 2. Fair round-robin scheduling across per-tenant queues
        responses = [
            LLMResponse(
                model="fake-model",
                text="done",
                stop_reason=StopReason.END_TURN,
                usage=Usage(input_tokens=10, output_tokens=5),
            )
            for _ in range(16)
        ]
        runner = AgentRunner(fake_redis, llm=ScriptedLLM(responses))
        scheduler = RoundRobinScheduler(fake_redis, runner, worker_id="worker-rr-1")
        executed = await scheduler.drain()

        assert len(executed) == 8
        assert all(state.status is RunStatus.SUCCEEDED for _, state in executed)

        claim_tenants = [tenant_id for tenant_id, _ in executed]
        # First 3 claims and next 3 claims must each visit all 3 tenants fairly.
        assert set(claim_tenants[:3]) == {"acme", "globex", "initech"}
        assert set(claim_tenants[3:6]) == {"acme", "globex", "initech"}

        # 3. Worker recorded token usage per tenant into hourly quota keys
        win = tokens_window(datetime.now(UTC))
        for t in ("acme", "globex", "initech"):
            used = await fake_redis.get(keys.quota_key("org_1", t, win))
            assert used is not None and int(used) > 0

        # 4. Zero cross-tenant event leakage
        worker_events = WorkerEventStore(fake_redis)
        all_tenants = ("acme", "globex", "initech")
        for owner, state in executed:
            ev_resp = await client.get(
                f"/v1/runs/{state.run_id}/events", headers=_auth(owner)
            )
            assert ev_resp.status_code == 200
            items = ev_resp.json()["items"]
            assert len(items) > 0
            assert all(
                item["tenant_id"] == owner and item["run_id"] == state.run_id
                for item in items
            )

            for other in all_tenants:
                if other == owner:
                    continue
                cross_run = await client.get(
                    f"/v1/runs/{state.run_id}", headers=_auth(other)
                )
                cross_ev = await client.get(
                    f"/v1/runs/{state.run_id}/events", headers=_auth(other)
                )
                assert cross_run.status_code == 404
                assert cross_ev.status_code == 404
                assert (
                    await worker_events.list_events("org_1", other, state.run_id) == []
                )

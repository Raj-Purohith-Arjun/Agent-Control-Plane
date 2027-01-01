from collections.abc import AsyncGenerator
from datetime import UTC, datetime

import fakeredis.aioredis
import pytest
from api.app import app, get_redis
from api.auth import mint_token
from api.quotas import tokens_window
from contracts import keys
from httpx import ASGITransport, AsyncClient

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


async def test_runs_per_hour_quota_returns_429_with_retry_after(
    fake_redis: fakeredis.aioredis.FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAX_RUNS_PER_HOUR", "2")
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        r1 = await client.post("/v1/runs", json={}, headers=_auth("acme"))
        r2 = await client.post("/v1/runs", json={}, headers=_auth("acme"))
        r3 = await client.post("/v1/runs", json={}, headers=_auth("acme"))

    assert r1.status_code == 201
    assert r2.status_code == 201
    assert r3.status_code == 429
    assert int(r3.headers["Retry-After"]) >= 1


async def test_tokens_per_hour_quota_returns_429_with_retry_after(
    fake_redis: fakeredis.aioredis.FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAX_RUNS_PER_HOUR", "100")
    monkeypatch.setenv("MAX_TOKENS_PER_HOUR", "500")
    win = tokens_window(datetime.now(UTC))
    await fake_redis.set(keys.quota_key("org_1", "acme", win), "500", ex=3600)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post("/v1/runs", json={}, headers=_auth("acme"))

    assert resp.status_code == 429
    assert int(resp.headers["Retry-After"]) >= 1


async def test_idempotency_replay_does_not_consume_quota(
    fake_redis: fakeredis.aioredis.FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAX_RUNS_PER_HOUR", "1")
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        headers = {**_auth("acme"), "Idempotency-Key": "idem-quota-1"}
        first = await client.post("/v1/runs", json={}, headers=headers)
        replay = await client.post("/v1/runs", json={}, headers=headers)
        second = await client.post("/v1/runs", json={}, headers=_auth("acme"))

    assert first.status_code == 201
    assert replay.status_code == 200
    assert replay.json()["run_id"] == first.json()["run_id"]
    assert second.status_code == 429


async def test_quota_isolation_between_tenants(
    fake_redis: fakeredis.aioredis.FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAX_RUNS_PER_HOUR", "1")
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        acme_1 = await client.post("/v1/runs", json={}, headers=_auth("acme"))
        acme_2 = await client.post("/v1/runs", json={}, headers=_auth("acme"))
        globex_1 = await client.post("/v1/runs", json={}, headers=_auth("globex"))

    assert acme_1.status_code == 201
    assert acme_2.status_code == 429
    assert globex_1.status_code == 201

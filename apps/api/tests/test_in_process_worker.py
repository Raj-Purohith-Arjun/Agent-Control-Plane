import asyncio
import json
from collections.abc import AsyncGenerator
from pathlib import Path

import fakeredis.aioredis
import pytest
from api.app import app, get_redis
from api.auth import mint_token
from api.in_process_worker import set_in_process_redis_factory
from contracts import RunStatus, keys
from httpx import ASGITransport, AsyncClient

SECRET = "test-jwt-secret-with-at-least-32-bytes"
REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JWT_SECRET", SECRET)
    monkeypatch.setenv("RUN_WORKER_IN_PROCESS", "1")
    monkeypatch.setenv("LLM_PROVIDER", "fake")


@pytest.fixture
async def fake_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)

    async def override_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
        yield redis

    app.dependency_overrides[get_redis] = override_redis
    set_in_process_redis_factory(lambda: redis)
    try:
        yield redis
    finally:
        set_in_process_redis_factory(None)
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


async def test_in_process_worker_executes_queued_run_via_lifespan(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        created = await client.post("/v1/runs", json={}, headers=_auth("acme"))
        assert created.status_code == 201
        run_id = created.json()["run_id"]

        final_status = None
        for _ in range(40):
            res = await client.get(f"/v1/runs/{run_id}", headers=_auth("acme"))
            assert res.status_code == 200
            final_status = res.json()["status"]
            if final_status == RunStatus.SUCCEEDED.value:
                break
            await asyncio.sleep(0.05)

        assert final_status == RunStatus.SUCCEEDED.value
        ev_resp = await client.get(f"/v1/runs/{run_id}/events", headers=_auth("acme"))
        assert ev_resp.status_code == 200
        ev_types = [item["type"] for item in ev_resp.json()["items"]]
        assert ev_types[0] == "run.queued"
        assert "run.started" in ev_types
        assert ev_types[-1] == "run.completed"


async def test_demo_run_ttl_sets_expiration_on_redis_keys(
    fake_redis: fakeredis.aioredis.FakeRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEMO_RUN_TTL_S", "60")
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        created = await client.post("/v1/runs", json={}, headers=_auth("acme"))
        assert created.status_code == 201
        run_id = created.json()["run_id"]

        for _ in range(40):
            res = await client.get(f"/v1/runs/{run_id}", headers=_auth("acme"))
            if res.json()["status"] == RunStatus.SUCCEEDED.value:
                break
            await asyncio.sleep(0.05)

        assert await fake_redis.ttl(keys.run_key("org_1", "acme", run_id)) > 0
        assert await fake_redis.ttl(keys.run_events_key("org_1", "acme", run_id)) > 0
        assert await fake_redis.ttl(keys.checkpoint_key("org_1", "acme", run_id)) > 0


def test_devcontainer_json_is_valid() -> None:
    devcontainer_path = REPO_ROOT / ".devcontainer" / "devcontainer.json"
    assert devcontainer_path.is_file()
    parsed = json.loads(devcontainer_path.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    assert "image" in parsed
    assert "features" in parsed
    assert parsed.get("forwardPorts") == [3000, 8000, 16686]

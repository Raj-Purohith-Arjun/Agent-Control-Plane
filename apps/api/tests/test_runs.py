import asyncio
from collections.abc import AsyncGenerator

import fakeredis.aioredis
import pytest
from api.app import app, get_redis
from api.auth import mint_token
from api.runs import RunStore, StaleVersionError
from contracts import HaltReason, RunConfig, RunState, RunStatus, keys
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


def _auth(tenant_id: str, scopes: list[str] | None = None) -> dict[str, str]:
    token = mint_token(
        org_id="org_1",
        tenant_id=tenant_id,
        scopes=["runs:read", "runs:write"] if scopes is None else scopes,
        secret=SECRET,
    )
    return {"Authorization": f"Bearer {token}"}


async def test_create_and_get_run_enqueues_to_tenant_stream(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        create_resp = await client.post(
            "/v1/runs",
            json={"max_steps": 7},
            headers=_auth("acme"),
        )
        assert create_resp.status_code == 201
        created = RunState.model_validate(create_resp.json())
        assert created.tenant_id == "acme"
        assert created.status is RunStatus.QUEUED
        assert created.version == 0
        assert created.config == RunConfig(max_steps=7)

        get_resp = await client.get(
            f"/v1/runs/{created.run_id}",
            headers=_auth("acme"),
        )
        assert get_resp.status_code == 200
        assert RunState.model_validate(get_resp.json()) == created

    entries = await fake_redis.xrange(keys.tenant_queue_key("org_1", "acme"))
    assert entries is not None
    assert len(entries) == 1
    assert entries[0][1] is not None
    assert entries[0][1]["run_id"] == created.run_id


async def test_create_run_idempotency_key_returns_original_run_once(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    headers = _auth("acme") | {"Idempotency-Key": "client-req:123/abc"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        first = await client.post("/v1/runs", json={}, headers=headers)
        second = await client.post("/v1/runs", json={}, headers=headers)

    assert first.status_code == 201
    assert second.status_code in (200, 201)
    assert second.json()["run_id"] == first.json()["run_id"]
    assert await fake_redis.xlen(keys.tenant_queue_key("org_1", "acme")) == 1
    assert await fake_redis.zcard(keys.tenant_runs_key("org_1", "acme")) == 1


async def test_concurrent_create_run_same_idempotency_key_is_atomic(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    headers = _auth("acme") | {"Idempotency-Key": "concurrent-req-1"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        r1, r2 = await asyncio.gather(
            client.post("/v1/runs", json={}, headers=headers),
            client.post("/v1/runs", json={}, headers=headers),
        )

    assert {r1.status_code, r2.status_code} <= {200, 201}
    assert r1.json()["run_id"] == r2.json()["run_id"]
    assert await fake_redis.xlen(keys.tenant_queue_key("org_1", "acme")) == 1
    assert await fake_redis.zcard(keys.tenant_runs_key("org_1", "acme")) == 1


async def test_list_runs_paginates_with_cursor_and_isolates_tenant(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        created_ids: list[str] = []
        for _ in range(3):
            resp = await client.post("/v1/runs", json={}, headers=_auth("acme"))
            assert resp.status_code == 201
            created_ids.append(resp.json()["run_id"])
            await asyncio.sleep(0.002)

        other = await client.post("/v1/runs", json={}, headers=_auth("globex"))
        assert other.status_code == 201
        other_id = other.json()["run_id"]

        page1 = await client.get("/v1/runs?limit=2", headers=_auth("acme"))
        assert page1.status_code == 200
        body1 = page1.json()
        assert len(body1["items"]) == 2
        assert body1["next_cursor"] is not None

        page2 = await client.get(
            f"/v1/runs?limit=2&cursor={body1['next_cursor']}",
            headers=_auth("acme"),
        )
        assert page2.status_code == 200
        body2 = page2.json()
        assert len(body2["items"]) == 1
        assert body2["next_cursor"] is None

    seen_ids = [item["run_id"] for item in body1["items"] + body2["items"]]
    assert set(seen_ids) == set(created_ids)
    assert other_id not in seen_ids


async def test_cancel_run_increments_version_and_cross_tenant_returns_404(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        created = await client.post("/v1/runs", json={}, headers=_auth("globex"))
        run_id = created.json()["run_id"]

        cross_cancel = await client.post(
            f"/v1/runs/{run_id}/cancel",
            headers=_auth("acme"),
        )
        assert cross_cancel.status_code == 404

        missing_cancel = await client.post(
            "/v1/runs/nonexistent_run/cancel",
            headers=_auth("acme"),
        )
        assert missing_cancel.status_code == 404

        cancel_resp = await client.post(
            f"/v1/runs/{run_id}/cancel",
            headers=_auth("globex"),
        )
        assert cancel_resp.status_code == 200
        cancelled = RunState.model_validate(cancel_resp.json())
        assert cancelled.status is RunStatus.CANCELLED
        assert cancelled.halt_reason is HaltReason.CANCELLED
        assert cancelled.version == 1


async def test_concurrent_cancel_and_step_write_cas_single_winner(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    store = RunStore(fake_redis)  # type: ignore[arg-type]
    state, _ = await store.create_run("org_1", "acme", RunConfig())
    assert state.version == 0

    async def do_cancel() -> RunState:
        return await store.cancel_run("org_1", "acme", state.run_id, expected_version=0)

    async def do_step() -> RunState:
        return await store.update_run_cas(
            "org_1",
            "acme",
            state.run_id,
            expected_version=0,
            updater=lambda s: s.model_copy(
                update={"status": RunStatus.RUNNING, "step": s.step + 1}
            ),
        )

    results = await asyncio.gather(do_cancel(), do_step(), return_exceptions=True)
    winners = [r for r in results if isinstance(r, RunState)]
    losers = [r for r in results if isinstance(r, StaleVersionError)]

    assert len(winners) == 1
    assert len(losers) == 1
    assert winners[0].version == 1

    persisted = await store.get_run("org_1", "acme", state.run_id)
    assert persisted == winners[0]


async def test_missing_scopes_return_403(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_create = await client.post(
            "/v1/runs", json={}, headers=_auth("acme", scopes=["runs:read"])
        )
        assert r_create.status_code == 403

        r_cancel = await client.post(
            "/v1/runs/run_1/cancel",
            headers=_auth("acme", scopes=["runs:read"]),
        )
        assert r_cancel.status_code == 403

        r_list = await client.get(
            "/v1/runs",
            headers=_auth("acme", scopes=["runs:write"]),
        )
        assert r_list.status_code == 403

from collections.abc import AsyncGenerator

import fakeredis.aioredis
import pytest
from api.app import app, get_redis
from api.auth import mint_token
from api.events import EventStore
from contracts import HaltReason, RunConfig, RunState, RunStatus, keys
from httpx import ASGITransport, AsyncClient
from worker.llm import ScriptedLLM
from worker.loop import AgentRunner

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


async def test_api_cancel_then_worker_iteration_emits_single_run_cancelled(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        create_resp = await client.post("/v1/runs", json={}, headers=_auth("acme"))
        assert create_resp.status_code == 201
        created = RunState.model_validate(create_resp.json())

        running = created.model_copy(update={"status": RunStatus.RUNNING, "version": 1})
        await fake_redis.hset(  # type: ignore[misc]
            keys.run_key("org_1", "acme", created.run_id),
            mapping={"state": running.model_dump_json(), "version": "1"},
        )
        store = EventStore(fake_redis)
        await store.append_event(
            "org_1", "acme", created.run_id, "run.started", {"prompt": "hi"}
        )

        cancel_resp = await client.post(
            f"/v1/runs/{created.run_id}/cancel", headers=_auth("acme")
        )
        assert cancel_resp.status_code == 200

    runner = AgentRunner(fake_redis, llm=ScriptedLLM([]))
    final = await runner.run(
        "org_1", "acme", created.run_id, worker_id="w1", prompt="hi"
    )
    assert final.status is RunStatus.CANCELLED
    assert final.halt_reason is HaltReason.CANCELLED

    page = await store.list_events("org_1", "acme", created.run_id, limit=50)
    cancelled_events = [e for e in page.items if e.type == "run.cancelled"]
    assert len(cancelled_events) == 1


async def test_cancel_terminal_run_returns_409_and_cancelled_is_idempotent(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1. Cancelling a SUCCEEDED run returns 409, status unchanged, no event appended.
        r1 = await client.post("/v1/runs", json={}, headers=_auth("acme"))
        assert r1.status_code == 201
        s1 = RunState.model_validate(r1.json())
        succeeded = s1.model_copy(
            update={"status": RunStatus.SUCCEEDED, "version": 1, "halt_reason": None}
        )
        await fake_redis.hset(  # type: ignore[misc]
            keys.run_key("org_1", "acme", s1.run_id),
            mapping={"state": succeeded.model_dump_json(), "version": "1"},
        )
        store = EventStore(fake_redis)
        await store.append_event("org_1", "acme", s1.run_id, "run.completed")
        before_count = await fake_redis.xlen(
            keys.run_events_key("org_1", "acme", s1.run_id)
        )

        resp_409 = await client.post(
            f"/v1/runs/{s1.run_id}/cancel", headers=_auth("acme")
        )
        assert resp_409.status_code == 409
        after_get = await client.get(f"/v1/runs/{s1.run_id}", headers=_auth("acme"))
        assert RunState.model_validate(after_get.json()).status is RunStatus.SUCCEEDED
        assert (
            await fake_redis.xlen(keys.run_events_key("org_1", "acme", s1.run_id))
            == before_count
        )

        # 2. Cancelling an already-CANCELLED run returns 200 with current state and appends nothing.
        r2 = await client.post(
            "/v1/runs", json=RunConfig().model_dump(), headers=_auth("acme")
        )
        assert r2.status_code == 201
        s2 = RunState.model_validate(r2.json())

        first_cancel = await client.post(
            f"/v1/runs/{s2.run_id}/cancel", headers=_auth("acme")
        )
        assert first_cancel.status_code == 200
        first_state = RunState.model_validate(first_cancel.json())
        events_after_first = await fake_redis.xlen(
            keys.run_events_key("org_1", "acme", s2.run_id)
        )

        second_cancel = await client.post(
            f"/v1/runs/{s2.run_id}/cancel", headers=_auth("acme")
        )
        assert second_cancel.status_code == 200
        second_state = RunState.model_validate(second_cancel.json())
        assert second_state == first_state
        assert (
            await fake_redis.xlen(keys.run_events_key("org_1", "acme", s2.run_id))
            == events_after_first
        )

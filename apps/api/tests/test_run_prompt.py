"""Tests for prompt persistence, scheduler fallback, and prompted replay."""

from collections.abc import AsyncGenerator
from pathlib import Path

import fakeredis.aioredis
import pytest
from api.app import app, get_redis
from api.auth import mint_token
from contracts import RunStatus
from httpx import ASGITransport, AsyncClient
from worker.llm import ScriptedLLM, get_script
from worker.loop import AgentRunner
from worker.scheduler import RoundRobinScheduler
from worker.tools import default_tools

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


def _auth(tenant_id: str = "acme") -> dict[str, str]:
    token = mint_token(
        org_id="org_1",
        tenant_id=tenant_id,
        scopes=["runs:read", "runs:write"],
        secret=SECRET,
    )
    return {"Authorization": f"Bearer {token}"}


async def test_run_created_with_prompt_executes_that_prompt(
    fake_redis: fakeredis.aioredis.FakeRedis, tmp_path: Path
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/v1/runs",
            json={"prompt": "Compute 6 * 7 and save it"},
            headers=_auth(),
        )
        assert resp.status_code == 201
        body = resp.json()
        assert body["prompt"] == "Compute 6 * 7 and save it"
        run_id = body["run_id"]

        runner = AgentRunner(
            fake_redis,  # type: ignore[arg-type]
            llm=ScriptedLLM(get_script("answer_directly")),
            tools=default_tools(tmp_path),
        )
        scheduler = RoundRobinScheduler(fake_redis, runner, worker_id="w-prompt")  # type: ignore[arg-type]
        claimed = await scheduler.run_once()
        assert claimed is not None
        _, final_state = claimed
        assert final_state.status is RunStatus.SUCCEEDED

        events = await client.get(f"/v1/runs/{run_id}/events", headers=_auth())
        assert events.status_code == 200
        started = next(
            ev for ev in events.json()["items"] if ev["type"] == "run.started"
        )
        assert started["payload"]["prompt"] == "Compute 6 * 7 and save it"


async def test_run_created_without_prompt_falls_back_to_default(
    fake_redis: fakeredis.aioredis.FakeRedis, tmp_path: Path
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post("/v1/runs", json={}, headers=_auth())
        assert resp.status_code == 201
        body = resp.json()
        assert body["prompt"] is None
        run_id = body["run_id"]

        runner = AgentRunner(
            fake_redis,  # type: ignore[arg-type]
            llm=ScriptedLLM(get_script("answer_directly")),
            tools=default_tools(tmp_path),
        )
        scheduler = RoundRobinScheduler(
            fake_redis,  # type: ignore[arg-type]
            runner,
            worker_id="w-fallback",
            default_prompt="Execute run",
        )
        claimed = await scheduler.run_once()
        assert claimed is not None
        _, final_state = claimed
        assert final_state.status is RunStatus.SUCCEEDED

        events = await client.get(f"/v1/runs/{run_id}/events", headers=_auth())
        assert events.status_code == 200
        started = next(
            ev for ev in events.json()["items"] if ev["type"] == "run.started"
        )
        assert started["payload"]["prompt"] == "Execute run"


async def test_replay_of_prompted_run_reproduces_it(
    fake_redis: fakeredis.aioredis.FakeRedis, tmp_path: Path
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/v1/runs",
            json={"prompt": "Replay this exact prompt", "max_steps": 5},
            headers=_auth(),
        )
        assert resp.status_code == 201
        run_id = resp.json()["run_id"]

        runner = AgentRunner(
            fake_redis,  # type: ignore[arg-type]
            llm=ScriptedLLM(get_script("answer_directly")),
            tools=default_tools(tmp_path),
        )
        scheduler = RoundRobinScheduler(fake_redis, runner, worker_id="w-replay")  # type: ignore[arg-type]
        await scheduler.run_once()

        replay_resp = await client.post(f"/v1/runs/{run_id}/replay", headers=_auth())
        assert replay_resp.status_code == 200
        report = replay_resp.json()
        assert report["matched"] is True
        assert report["status"] == "succeeded"

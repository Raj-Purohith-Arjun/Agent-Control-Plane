from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any, cast

import fakeredis.aioredis
import pytest
from api.app import app, get_redis
from api.auth import mint_token
from contracts import RunStatus, ToolCall, keys
from httpx import ASGITransport, AsyncClient
from worker.llm import LLMResponse, ScriptedLLM, StopReason, Usage
from worker.loop import AgentRunner
from worker.tools import CalculatorTool, WriteFileTool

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


async def _create_and_execute_multi_step_run(
    client: AsyncClient,
    fake_redis: fakeredis.aioredis.FakeRedis,
    tmp_path: Path,
    *,
    write_calls: list[str],
) -> str:
    created = await client.post(
        "/v1/runs", json={"max_steps": 5, "max_tokens": 500}, headers=_auth("acme")
    )
    assert created.status_code == 201
    run_id = str(created.json()["run_id"])

    class SpyWriteFileTool(WriteFileTool):
        async def run(self, args):  # type: ignore[override]
            write_calls.append(args.path)
            return await super().run(args)

    responses = [
        LLMResponse(
            model="fake-model",
            text="calc first",
            stop_reason=StopReason.TOOL_USE,
            tool_calls=[
                ToolCall(id="c1", name="calculator", arguments={"expression": "6 * 7"})
            ],
            usage=Usage(input_tokens=10, output_tokens=10),
        ),
        LLMResponse(
            model="fake-model",
            text="write file",
            stop_reason=StopReason.TOOL_USE,
            tool_calls=[
                ToolCall(
                    id="c2",
                    name="write_file",
                    arguments={"path": "out.txt", "content": "42"},
                )
            ],
            usage=Usage(input_tokens=10, output_tokens=10),
        ),
        LLMResponse(
            model="fake-model",
            text="done",
            stop_reason=StopReason.END_TURN,
            usage=Usage(input_tokens=10, output_tokens=5),
        ),
    ]
    runner = AgentRunner(
        fake_redis,
        llm=ScriptedLLM(responses),
        tools=[CalculatorTool(), SpyWriteFileTool(tmp_path)],
    )
    state = await runner.run(
        "org_1", "acme", run_id, worker_id="w1", prompt="compute and save"
    )
    assert state.status is RunStatus.SUCCEEDED
    assert state.halt_reason is None
    assert len(write_calls) == 1
    return run_id


async def test_replay_is_byte_identical_and_skips_side_effects(
    fake_redis: fakeredis.aioredis.FakeRedis, tmp_path: Path
) -> None:
    write_calls: list[str] = []
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        run_id = await _create_and_execute_multi_step_run(
            client, fake_redis, tmp_path, write_calls=write_calls
        )
        assert len(write_calls) == 1

        replay_resp = await client.post(
            f"/v1/runs/{run_id}/replay", headers=_auth("acme")
        )
        assert replay_resp.status_code == 200
        body = replay_resp.json()
        assert body["matched"] is True
        assert body["side_effects_skipped"] >= 1
        assert body["status"] == RunStatus.SUCCEEDED.value
        assert body["halt_reason"] is None
        assert len(body["trajectory_digest"]) == 64
        # Side-effecting WriteFileTool.run MUST NOT be re-fired during replay.
        assert len(write_calls) == 1


async def test_replay_detects_tampered_event_payload(
    fake_redis: fakeredis.aioredis.FakeRedis, tmp_path: Path
) -> None:
    write_calls: list[str] = []
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        run_id = await _create_and_execute_multi_step_run(
            client, fake_redis, tmp_path, write_calls=write_calls
        )
        ev_key = keys.run_events_key("org_1", "acme", run_id)
        rows = cast(
            list[tuple[str, dict[str, str]]],
            (await fake_redis.xrange(ev_key, "-", "+")) or [],
        )
        await fake_redis.delete(ev_key)
        for idx, (entry_id, fields) in enumerate(rows):
            # xadd's mapping type is invariant, so dict[str, str] is rejected.
            mutated = cast(dict[Any, Any], dict(fields))
            if idx == 1:
                mutated["payload"] = '{"prompt":"tampered"}'
            await fake_redis.xadd(ev_key, mutated, id=entry_id)

        resp = await client.post(f"/v1/runs/{run_id}/replay", headers=_auth("acme"))
        assert resp.status_code == 409


async def test_replay_detects_deleted_event_in_stream(
    fake_redis: fakeredis.aioredis.FakeRedis, tmp_path: Path
) -> None:
    write_calls: list[str] = []
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        run_id = await _create_and_execute_multi_step_run(
            client, fake_redis, tmp_path, write_calls=write_calls
        )
        ev_key = keys.run_events_key("org_1", "acme", run_id)
        rows = cast(
            list[tuple[str, dict[str, str]]],
            (await fake_redis.xrange(ev_key, "-", "+")) or [],
        )
        await fake_redis.xdel(ev_key, rows[2][0])

        resp = await client.post(f"/v1/runs/{run_id}/replay", headers=_auth("acme"))
        assert resp.status_code == 409


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("event_hash", None),
        ("prev_hash", None),
        # ts is not hashed, so these pass the chain checks.
        ("ts", None),
        ("ts", "not-a-timestamp"),
    ],
)
async def test_replay_rejects_malformed_event_with_409(
    fake_redis: fakeredis.aioredis.FakeRedis,
    tmp_path: Path,
    field: str,
    value: str | None,
) -> None:
    write_calls: list[str] = []
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        run_id = await _create_and_execute_multi_step_run(
            client, fake_redis, tmp_path, write_calls=write_calls
        )
        ev_key = keys.run_events_key("org_1", "acme", run_id)
        rows = cast(
            list[tuple[str, dict[str, str]]],
            (await fake_redis.xrange(ev_key, "-", "+")) or [],
        )
        await fake_redis.delete(ev_key)
        for idx, (entry_id, fields) in enumerate(rows):
            mutated = cast(dict[Any, Any], dict(fields))
            if idx == 1:
                if value is None:
                    del mutated[field]
                else:
                    mutated[field] = value
            await fake_redis.xadd(ev_key, mutated, id=entry_id)

        resp = await client.post(f"/v1/runs/{run_id}/replay", headers=_auth("acme"))
        assert resp.status_code == 409
        assert resp.json()["detail"] == "malformed event at seq 2"


@pytest.mark.parametrize("keep_key", [False, True], ids=["deleted", "empty"])
async def test_replay_rejects_missing_or_empty_stream_with_409(
    fake_redis: fakeredis.aioredis.FakeRedis, tmp_path: Path, keep_key: bool
) -> None:
    write_calls: list[str] = []
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        run_id = await _create_and_execute_multi_step_run(
            client, fake_redis, tmp_path, write_calls=write_calls
        )
        ev_key = keys.run_events_key("org_1", "acme", run_id)
        if keep_key:
            rows = cast(
                list[tuple[str, dict[str, str]]],
                (await fake_redis.xrange(ev_key, "-", "+")) or [],
            )
            await fake_redis.xdel(ev_key, *(entry_id for entry_id, _ in rows))
        else:
            await fake_redis.delete(ev_key)
        assert await fake_redis.exists(ev_key) == int(keep_key)
        assert await fake_redis.xlen(ev_key) == 0

        resp = await client.post(f"/v1/runs/{run_id}/replay", headers=_auth("acme"))
        assert resp.status_code == 409
        assert resp.json()["detail"] == "event stream is empty"


async def test_replay_cross_tenant_returns_404_and_missing_scope_403(
    fake_redis: fakeredis.aioredis.FakeRedis, tmp_path: Path
) -> None:
    write_calls: list[str] = []
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        run_id = await _create_and_execute_multi_step_run(
            client, fake_redis, tmp_path, write_calls=write_calls
        )
        cross = await client.post(f"/v1/runs/{run_id}/replay", headers=_auth("globex"))
        assert cross.status_code == 404

        read_only = await client.post(
            f"/v1/runs/{run_id}/replay", headers=_auth("acme", scopes=["runs:read"])
        )
        assert read_only.status_code == 403

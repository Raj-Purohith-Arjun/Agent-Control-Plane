"""Hash-consistent but schema-invalid events must fail verification with 409."""

import json
from collections.abc import AsyncGenerator
from typing import Any

import fakeredis.aioredis
import pytest
from api.app import app, get_redis
from api.auth import mint_token
from contracts import GENESIS_HASH, compute_event_hash, keys
from httpx import ASGITransport, AsyncClient

SECRET = "test-jwt-secret-with-at-least-32-bytes"


@pytest.fixture
async def fake_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
    monkeypatch.setenv("JWT_SECRET", SECRET)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)

    async def override_redis() -> AsyncGenerator[fakeredis.aioredis.FakeRedis, None]:
        yield redis

    app.dependency_overrides[get_redis] = override_redis
    try:
        yield redis
    finally:
        app.dependency_overrides.clear()
        await redis.aclose()


async def _write_chain(
    redis: fakeredis.aioredis.FakeRedis,
    stream_key: str,
    events: list[tuple[str, dict[str, Any]]],
) -> None:
    """Replace the stream with a correctly hashed chain, as a forger could."""
    await redis.delete(stream_key)
    prev = GENESIS_HASH
    for seq, (event_type, payload) in enumerate(events, start=1):
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        digest = compute_event_hash(seq, event_type, body, prev)
        await redis.xadd(
            stream_key,
            {
                "seq": str(seq),
                "type": event_type,
                "ts": "2026-11-30T00:00:00+00:00",
                "payload": body,
                "prev_hash": prev,
                "event_hash": digest,
            },
            id=f"{seq}-0",
        )
        prev = digest


@pytest.mark.parametrize(
    "override",
    [
        {"stop_reason": "bogus"},
        {"input_tokens": "many"},
        {"output_tokens": -1},
        {"tool_calls": [{"id": "c1"}]},
    ],
    ids=["stop_reason", "token_type", "negative_tokens", "tool_calls"],
)
async def test_replay_rejects_invalid_llm_response_payload_with_409(
    fake_redis: fakeredis.aioredis.FakeRedis, override: dict[str, Any]
) -> None:
    token = mint_token(
        org_id="org_1",
        tenant_id="acme",
        scopes=["runs:read", "runs:write"],
        secret=SECRET,
    )
    headers = {"Authorization": f"Bearer {token}"}
    response = {
        "step": 1,
        "model": "fake-model",
        "text": "done",
        "stop_reason": "end_turn",
        "tokens": 2,
        "input_tokens": 1,
        "output_tokens": 1,
        "tool_calls": [],
    }
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        created = await client.post("/v1/runs", headers=headers)
        run_id = str(created.json()["run_id"])
        await _write_chain(
            fake_redis,
            keys.run_events_key("org_1", "acme", run_id),
            [
                ("run.queued", {}),
                ("run.started", {"prompt": "hi"}),
                ("llm.response", response | override),
            ],
        )

        resp = await client.post(f"/v1/runs/{run_id}/replay", headers=headers)
        assert resp.status_code == 409
        assert resp.json()["detail"] == "malformed event at seq 3"


async def test_replay_rejects_deeply_nested_payload_with_409(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    token = mint_token(
        org_id="org_1",
        tenant_id="acme",
        scopes=["runs:read", "runs:write"],
        secret=SECRET,
    )
    headers = {"Authorization": f"Bearer {token}"}
    # Whether json.loads overflows here depends on the platform's stack size. The
    # hash is correct, so the event is rejected as malformed either way.
    depth = 100_000
    nested = '{"v":' + "[" * depth + "]" * depth + "}"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        created = await client.post("/v1/runs", headers=headers)
        run_id = str(created.json()["run_id"])
        stream_key = keys.run_events_key("org_1", "acme", run_id)
        await fake_redis.delete(stream_key)
        await fake_redis.xadd(
            stream_key,
            {
                "seq": "1",
                "type": "run.queued",
                "ts": "2026-11-30T00:00:00+00:00",
                "payload": nested,
                "prev_hash": GENESIS_HASH,
                "event_hash": compute_event_hash(1, "run.queued", nested, GENESIS_HASH),
            },
            id="1-0",
        )

        resp = await client.post(f"/v1/runs/{run_id}/replay", headers=headers)
        assert resp.status_code == 409
        assert resp.json()["detail"] == "malformed event at seq 1"


async def test_replay_returns_409_when_decoding_raises_recursion_error(
    fake_redis: fakeredis.aioredis.FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    def overflow(data: Any) -> str:
        raise RecursionError("simulated stack overflow")

    # Forces the branch on every platform, independent of stack size.
    monkeypatch.setattr("worker.replay_verify.canonical_json", overflow)
    token = mint_token(
        org_id="org_1",
        tenant_id="acme",
        scopes=["runs:read", "runs:write"],
        secret=SECRET,
    )
    headers = {"Authorization": f"Bearer {token}"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        created = await client.post("/v1/runs", headers=headers)
        run_id = str(created.json()["run_id"])

        resp = await client.post(f"/v1/runs/{run_id}/replay", headers=headers)
        assert resp.status_code == 409
        assert resp.json()["detail"] == "malformed event at seq 1"


async def test_cancel_endpoint_emits_halt_reason(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    token = mint_token(
        org_id="org_1",
        tenant_id="acme",
        scopes=["runs:read", "runs:write"],
        secret=SECRET,
    )
    headers = {"Authorization": f"Bearer {token}"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        created = await client.post("/v1/runs", headers=headers)
        run_id = str(created.json()["run_id"])
        cancelled = await client.post(f"/v1/runs/{run_id}/cancel", headers=headers)
        assert cancelled.status_code == 200

        page = await client.get(f"/v1/runs/{run_id}/events", headers=headers)
        last = page.json()["items"][-1]
        assert last["type"] == "run.cancelled"
        assert last["payload"] == {"halt_reason": "cancelled"}

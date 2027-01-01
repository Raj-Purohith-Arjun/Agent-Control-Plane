import asyncio
import json
from collections.abc import AsyncGenerator

import fakeredis.aioredis
import pytest
from api.app import app, get_redis
from api.auth import mint_token
from api.events import EventStore
from contracts import Event, keys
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


def _parse_sse_frames(raw_lines: list[str]) -> list[tuple[int, str, Event]]:
    frames: list[tuple[int, str, Event]] = []
    cur_id: int | None = None
    cur_event: str | None = None
    cur_data: str | None = None
    for line in raw_lines:
        if line == "":
            if cur_id is not None and cur_event is not None and cur_data is not None:
                frames.append((cur_id, cur_event, Event.model_validate_json(cur_data)))
            cur_id = cur_event = cur_data = None
        elif line.startswith("id: "):
            cur_id = int(line.removeprefix("id: "))
        elif line.startswith("event: "):
            cur_event = line.removeprefix("event: ")
        elif line.startswith("data: "):
            cur_data = line.removeprefix("data: ")
    return frames


async def test_create_and_cancel_run_emit_events(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        created = await client.post("/v1/runs", json={}, headers=_auth("acme"))
        assert created.status_code == 201
        run_id = created.json()["run_id"]

        events_resp = await client.get(
            f"/v1/runs/{run_id}/events", headers=_auth("acme")
        )
        assert events_resp.status_code == 200
        items = [Event.model_validate(e) for e in events_resp.json()["items"]]
        assert len(items) == 1
        assert items[0].seq == 1
        assert items[0].type == "run.queued"

        cancelled = await client.post(
            f"/v1/runs/{run_id}/cancel", headers=_auth("acme")
        )
        assert cancelled.status_code == 200

        events_after = await client.get(
            f"/v1/runs/{run_id}/events?after_seq=1", headers=_auth("acme")
        )
        assert events_after.status_code == 200
        items_after = [Event.model_validate(e) for e in events_after.json()["items"]]
        assert len(items_after) == 1
        assert items_after[0].seq == 2
        assert items_after[0].type == "run.cancelled"


async def test_list_events_paginates_without_gaps_or_duplicates(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        created = await client.post("/v1/runs", json={}, headers=_auth("acme"))
        run_id = created.json()["run_id"]

        store = EventStore(fake_redis)  # type: ignore[arg-type]
        for step in range(1, 5):
            await store.append_event(
                "org_1", "acme", run_id, "step.started", {"step": step}
            )

        p1 = await client.get(
            f"/v1/runs/{run_id}/events?limit=2", headers=_auth("acme")
        )
        assert p1.status_code == 200
        b1 = p1.json()
        assert [e["seq"] for e in b1["items"]] == [1, 2]
        assert b1["next_after_seq"] == 2

        p2 = await client.get(
            f"/v1/runs/{run_id}/events?after_seq=2&limit=2", headers=_auth("acme")
        )
        assert p2.status_code == 200
        b2 = p2.json()
        assert [e["seq"] for e in b2["items"]] == [3, 4]
        assert b2["next_after_seq"] == 4

        p3 = await client.get(
            f"/v1/runs/{run_id}/events?after_seq=4&limit=2", headers=_auth("acme")
        )
        assert p3.status_code == 200
        b3 = p3.json()
        assert [e["seq"] for e in b3["items"]] == [5]
        assert b3["next_after_seq"] is None


async def test_events_and_stream_cross_tenant_404_and_scope_403(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        created = await client.post("/v1/runs", json={}, headers=_auth("globex"))
        run_id = created.json()["run_id"]

        r_events_cross = await client.get(
            f"/v1/runs/{run_id}/events", headers=_auth("acme")
        )
        assert r_events_cross.status_code == 404

        r_stream_cross = await client.get(
            f"/v1/runs/{run_id}/stream", headers=_auth("acme")
        )
        assert r_stream_cross.status_code == 404

        r_events_scope = await client.get(
            f"/v1/runs/{run_id}/events",
            headers=_auth("globex", scopes=["runs:write"]),
        )
        assert r_events_scope.status_code == 403

        r_stream_scope = await client.get(
            f"/v1/runs/{run_id}/stream",
            headers=_auth("globex", scopes=["runs:write"]),
        )
        assert r_stream_scope.status_code == 403


async def test_sse_resumes_losslessly_with_last_event_id(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        created = await client.post("/v1/runs", json={}, headers=_auth("acme"))
        run_id = created.json()["run_id"]

        store = EventStore(fake_redis)  # type: ignore[arg-type]
        await store.append_event("org_1", "acme", run_id, "run.started")
        await store.append_event("org_1", "acme", run_id, "step.started", {"step": 1})
        await store.append_event("org_1", "acme", run_id, "llm.request", {"step": 1})
        await store.append_event("org_1", "acme", run_id, "llm.response", {"step": 1})
        await store.append_event("org_1", "acme", run_id, "run.completed")

        first_three_lines: list[str] = []
        async with client.stream(
            "GET", f"/v1/runs/{run_id}/stream", headers=_auth("acme")
        ) as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            seen_frames = 0
            async for line in resp.aiter_lines():
                first_three_lines.append(line)
                if line == "":
                    seen_frames += 1
                    if seen_frames == 3:
                        break

        first_frames = _parse_sse_frames(first_three_lines)
        assert [f[0] for f in first_frames] == [1, 2, 3]

        resumed_resp = await client.get(
            f"/v1/runs/{run_id}/stream",
            headers=_auth("acme") | {"Last-Event-ID": "3"},
        )
        assert resumed_resp.status_code == 200
        resumed_frames = _parse_sse_frames(resumed_resp.text.splitlines())
        assert [f[0] for f in resumed_frames] == [4, 5, 6]
        assert [f[2].type for f in resumed_frames] == [
            "llm.request",
            "llm.response",
            "run.completed",
        ]


async def test_sse_live_blocking_xread_receives_new_events_and_closes(
    fake_redis: fakeredis.aioredis.FakeRedis,
) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        created = await client.post("/v1/runs", json={}, headers=_auth("acme"))
        run_id = created.json()["run_id"]
        store = EventStore(fake_redis)  # type: ignore[arg-type]

        async def emit_later() -> None:
            await asyncio.sleep(0.05)
            await store.append_event(
                "org_1", "acme", run_id, "step.started", {"step": 1}
            )
            await asyncio.sleep(0.02)
            await store.append_event("org_1", "acme", run_id, "run.completed")

        emitter = asyncio.create_task(emit_later())
        try:
            async with client.stream(
                "GET", f"/v1/runs/{run_id}/stream", headers=_auth("acme")
            ) as resp:
                assert resp.status_code == 200
                lines = [line async for line in resp.aiter_lines()]
        finally:
            await emitter

    frames = _parse_sse_frames(lines)
    assert [f[0] for f in frames] == [1, 2, 3]
    assert [f[2].type for f in frames] == [
        "run.queued",
        "step.started",
        "run.completed",
    ]
    assert json.loads(frames[1][2].model_dump_json())["payload"] == {"step": 1}
    assert await fake_redis.xlen(keys.run_events_key("org_1", "acme", run_id)) == 3

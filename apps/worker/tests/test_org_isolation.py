"""Organizations that use the same tenant names never see each other's runs."""

import asyncio
import json
from collections.abc import AsyncGenerator
from itertools import product

import pytest
from api.app import app, get_redis
from api.auth import mint_token
from contracts import RunState, RunStatus, keys
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from takeover_support import CHARGE, ChargeTool, Clock, FakeRedis, StepLLM, answer
from worker.events import WorkerEventStore
from worker.lease import Lease, LeaseManager, RunNotFoundError
from worker.loop import AgentRunner
from worker.scheduler import RoundRobinScheduler

SECRET = "test-jwt-secret-with-at-least-32-bytes"
ORGS = ("north", "south", "west")
TENANTS = ("acme", "globex", "initech")
Caller = tuple[str, str]
CALLERS: list[Caller] = list(product(ORGS, TENANTS))


class RecordingRedis(FakeRedis):
    """Remembers the KEYS of every Lua call."""

    def __init__(self) -> None:
        super().__init__(decode_responses=True)
        self.script_keys: list[tuple[str, ...]] = []

    async def eval(self, script: str, numkeys: int, *args: str) -> object:  # type: ignore[override]
        self.script_keys.append(args[:numkeys])
        return await super().eval(script, numkeys, *args)  # type: ignore[misc]


@pytest.fixture
async def redis() -> AsyncGenerator[RecordingRedis, None]:
    client = RecordingRedis()
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
async def client(
    redis: RecordingRedis, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[AsyncClient, None]:
    monkeypatch.setenv("JWT_SECRET", SECRET)
    app.dependency_overrides[get_redis] = lambda: redis
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            yield http
    finally:
        app.dependency_overrides.clear()


def _auth(caller: Caller) -> dict[str, str]:
    org_id, tenant_id = caller
    token = mint_token(
        org_id=org_id,
        tenant_id=tenant_id,
        scopes=["runs:read", "runs:write"],
        secret=SECRET,
    )
    return {"Authorization": f"Bearer {token}"}


def _scheduler(redis: FakeRedis, name: str, clock: Clock) -> RoundRobinScheduler:
    llm = StepLLM(answer(CHARGE), answer())
    runner = AgentRunner(redis, llm=llm, tools=[ChargeTool()])
    return RoundRobinScheduler(redis, runner, worker_id=name, clock=clock)


async def _create(client: AsyncClient, caller: Caller, n: int) -> str:
    # Every caller sends the same idempotency keys, which must not collide.
    response = await client.post(
        "/v1/runs",
        json={"prompt": "/".join(caller)},
        headers=_auth(caller) | {"Idempotency-Key": f"job-{n}"},
    )
    assert response.status_code == 201
    return str(response.json()["run_id"])


async def _stream(client: AsyncClient, caller: Caller, run_id: str) -> list[dict]:  # type: ignore[type-arg]
    response = await client.get(f"/v1/runs/{run_id}/stream", headers=_auth(caller))
    assert response.status_code == 200
    lines = response.text.splitlines()
    return [json.loads(x.removeprefix("data: ")) for x in lines if x[:6] == "data: "]


async def test_three_orgs_with_the_same_tenant_names_stay_isolated(
    client: AsyncClient, redis: RecordingRedis
) -> None:
    jobs = list(product(CALLERS, range(2)))
    run_ids = await asyncio.gather(*(_create(client, c, n) for c, n in jobs))
    owned = [
        (caller, run_id) for (caller, _), run_id in zip(jobs, run_ids, strict=True)
    ]
    assert len(set(run_ids)) == 18

    # Every stream is open while three workers run everything at once.
    clock = Clock()
    workers = [_scheduler(redis, f"w{n}", clock) for n in range(3)]
    streams, finished = await asyncio.gather(
        asyncio.gather(*(_stream(client, caller, run) for caller, run in owned)),
        asyncio.gather(*(w.drain() for w in workers)),
    )
    states = [state for done in finished for _, state in done]
    assert sorted(s.run_id for s in states) == sorted(run_ids)
    assert {s.status for s in states} == {RunStatus.SUCCEEDED}

    for (caller, run_id), streamed in zip(owned, streams, strict=True):
        page = await client.get(f"/v1/runs/{run_id}/events", headers=_auth(caller))
        assert page.json()["items"] == streamed
        assert streamed[-1]["type"] == "run.completed"
        assert {(e["tenant_id"], e["run_id"]) for e in streamed} == {
            (caller[1], run_id)
        }
        started = [e["payload"] for e in streamed if e["type"] == "run.started"]
        assert started == [{"prompt": "/".join(caller)}]

    for caller in CALLERS:
        items = (await client.get("/v1/runs", headers=_auth(caller))).json()["items"]
        assert {i["run_id"] for i in items} == {r for c, r in owned if c == caller}
        assert {(i["org_id"], i["tenant_id"]) for i in items} == {caller}

    prefixes = tuple(f"acp:{{{org}}}:t:{tenant}:" for org, tenant in CALLERS)
    assert [k async for k in redis.scan_iter() if not k.startswith(prefixes)] == []


async def test_every_cross_org_request_returns_404(
    client: AsyncClient, redis: RecordingRedis
) -> None:
    owned = [(caller, await _create(client, caller, 0)) for caller in CALLERS]
    before = {k: await redis.type(k) async for k in redis.scan_iter()}
    paths = ["", "/events", "/stream", "/cancel", "/replay"]
    leaks = []
    for (owner, run_id), caller, path in product(owned, CALLERS, paths):
        if caller[0] == owner[0]:
            continue
        method = "POST" if path in ("/cancel", "/replay") else "GET"
        response = await client.request(
            method, f"/v1/runs/{run_id}{path}", headers=_auth(caller)
        )
        if (response.status_code, response.json()) != (
            404,
            {"detail": "run not found"},
        ):
            leaks.append((owner, caller, path, response.status_code))
    assert leaks == []

    assert {k: await redis.type(k) async for k in redis.scan_iter()} == before
    for owner, run_id in owned:
        own = await client.get(f"/v1/runs/{run_id}", headers=_auth(owner))
        assert (own.json()["status"], own.json()["version"]) == ("queued", 0)


async def test_same_tenant_and_run_id_in_two_orgs_share_no_state(
    redis: RecordingRedis,
) -> None:
    leases, events = LeaseManager(redis), WorkerEventStore(redis)
    state = RunState(org_id="north", tenant_id="acme", run_id="run_1")
    await redis.hset(  # type: ignore[misc]
        keys.run_key("north", "acme", "run_1"),
        mapping={"state": state.model_dump_json(), "version": "0"},
    )
    await events.append_event("north", "acme", "run_1", "run.queued")

    assert await leases.get_run("north", "acme", "run_1") == state
    with pytest.raises(RunNotFoundError):
        await leases.get_run("south", "acme", "run_1")
    assert await events.list_events("south", "acme", "run_1") == []

    north = await leases.claim_run("north", "acme", "run_1", worker_id="w1")
    south = await leases.claim_run("south", "acme", "run_1", worker_id="w2")
    assert north is not None and south is not None
    assert (north.org_id, north.fence_token) == ("north", 1)
    assert (south.org_id, south.fence_token) == ("south", 1)
    with pytest.raises(RunNotFoundError):
        await leases.write_state_fenced(
            south, expected_version=0, updater=lambda s: s.model_copy()
        )


async def test_every_lua_script_stays_inside_one_org_hash_tag(
    client: AsyncClient, redis: RecordingRedis
) -> None:
    clock = Clock()
    north = ("north", "acme")
    await _create(client, north, 0)
    plain = await client.post("/v1/runs", json={}, headers=_auth(north))
    cancelled = await client.post("/v1/runs", json={}, headers=_auth(north))
    cancel_path = f"/v1/runs/{cancelled.json()['run_id']}/cancel"
    assert (await client.post(cancel_path, headers=_auth(north))).status_code == 200

    # One run is claimed by a worker that dies, so the re-queue script runs too.
    assert await _scheduler(redis, "w1", clock).claim_next() is not None
    clock.now += 31
    finished = await _scheduler(redis, "w2", clock).drain()
    assert len(finished) == 3
    assert plain.json()["run_id"] in {state.run_id for _, state in finished}

    assert max(len(used) for used in redis.script_keys) == 4
    untagged = [
        used
        for used in redis.script_keys
        if not all(key.startswith("acp:{north}:t:acme:") for key in used)
    ]
    assert untagged == []


@pytest.mark.parametrize("suffix", ["queue", "inflight"])
@pytest.mark.parametrize("scope", ["{{north}}:t:acme", "{north}:t:a b"])
async def test_malformed_key_in_redis_does_not_stop_the_scheduler(
    client: AsyncClient, redis: RecordingRedis, scope: str, suffix: str
) -> None:
    run_id = await _create(client, ("south", "acme"), 0)
    await redis.set(f"acp:{scope}:{suffix}", "not ours")

    finished = await _scheduler(redis, "w1", Clock()).drain()
    assert [state.run_id for _, state in finished] == [run_id]


@pytest.mark.parametrize("model", [RunState, Lease])
@pytest.mark.parametrize("org_id", [None, "", "a:b", "a}"])
def test_run_state_and_lease_require_a_safe_org_id(
    model: type[RunState] | type[Lease], org_id: str | None
) -> None:
    fields: dict[str, object] = {"tenant_id": "acme", "run_id": "run_1"}
    if model is Lease:
        fields |= {"worker_id": "w1", "fence_token": 1, "ttl_ms": 1000}
    model.model_validate(fields | {"org_id": "north"})
    with pytest.raises(ValidationError) as caught:
        model.model_validate(fields if org_id is None else fields | {"org_id": org_id})
    assert [error["loc"] for error in caught.value.errors()] == [("org_id",)]

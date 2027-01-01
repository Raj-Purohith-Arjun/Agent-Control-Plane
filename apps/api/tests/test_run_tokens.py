"""Run tokens: issued once per run, tied to it by jti, and dead when it ends."""

import time
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any

import pytest
from api.runs import RunStore
from contracts import HaltReason, RunStatus, keys
from credential_support import (
    Api,
    bearer,
    claims_of,
    console_claims,
    create_run,
    new_org_key,
    open_api,
    sign,
)


@pytest.fixture
async def api(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[Api, None]:
    async with open_api(monkeypatch) as opened:
        yield opened


async def _run_with_token(api: Api, **body: Any) -> tuple[dict[str, Any], str]:
    run = await create_run(api, await new_org_key(api, "north"), "acme", **body)
    token: str = run.pop("run_token")
    return run, token


async def _status(api: Api, token: str) -> int:
    return (await api.http.get("/v1/run", headers=bearer(token))).status_code


async def test_run_token_claims_and_stored_jti(api: Api) -> None:
    run, token = await _run_with_token(api, max_wall_clock_s=77)
    claims = claims_of(token)
    created = int(datetime.fromisoformat(run["created_at"]).timestamp())
    jti = claims.pop("jti")
    assert claims == {
        "aud": "acp-run",
        "org_id": "north",
        "tenant_id": "acme",
        "run_id": run["run_id"],
        "exp": created + 77 + 300,
    }
    run_key = keys.run_key("north", "acme", run["run_id"])
    assert await api.redis.hget(run_key, "run_token_jti") == jti
    assert jti not in str(run)


async def test_run_token_returns_its_own_run(api: Api) -> None:
    run, token = await _run_with_token(api, prompt="hello")
    await _run_with_token(api)
    response = await api.http.get("/v1/run", headers=bearer(token))
    assert response.status_code == 200
    assert response.json() == run


async def test_run_token_survives_a_state_update(api: Api) -> None:
    run, token = await _run_with_token(api)
    await RunStore(api.redis).update_run_cas(
        "north",
        "acme",
        run["run_id"],
        0,
        lambda s: s.model_copy(update={"status": RunStatus.RUNNING}),
    )
    response = await api.http.get("/v1/run", headers=bearer(token))
    assert response.json()["status"] == "running"


async def test_expired_run_token_returns_401(api: Api) -> None:
    _, token = await _run_with_token(api)
    claims = claims_of(token)
    assert await _status(api, sign(claims)) == 200
    assert await _status(api, sign(claims, exp=int(time.time()) - 1)) == 401


@pytest.mark.parametrize(
    ("status", "halt_reason"),
    [
        (RunStatus.SUCCEEDED, None),
        (RunStatus.FAILED, HaltReason.ERROR),
        (RunStatus.HALTED, HaltReason.MAX_STEPS),
        (RunStatus.CANCELLED, HaltReason.CANCELLED),
    ],
)
async def test_token_of_a_terminal_run_returns_409(
    api: Api, status: RunStatus, halt_reason: HaltReason | None
) -> None:
    run, token = await _run_with_token(api)
    assert await _status(api, token) == 200
    await RunStore(api.redis).update_run_cas(
        "north",
        "acme",
        run["run_id"],
        0,
        lambda s: s.model_copy(update={"status": status, "halt_reason": halt_reason}),
    )
    assert await _status(api, token) == 409


async def test_jti_mismatch_returns_401_even_when_terminal(api: Api) -> None:
    run, token = await _run_with_token(api)
    forged = sign(claims_of(token), jti="0" * 32)
    assert await _status(api, token) == 200
    assert await _status(api, forged) == 401

    await RunStore(api.redis).cancel_run("north", "acme", run["run_id"])
    assert await _status(api, token) == 409
    assert await _status(api, forged) == 401


async def test_token_of_a_missing_run_returns_401(api: Api) -> None:
    run, token = await _run_with_token(api)
    claims = claims_of(token)
    assert await _status(api, token) == 200
    for change in ({"run_id": "run_x"}, {"tenant_id": "globex"}, {"org_id": "south"}):
        assert await _status(api, sign(claims, **change)) == 401, change
    await api.redis.delete(keys.run_key("north", "acme", run["run_id"]))
    assert await _status(api, token) == 401


async def test_run_created_from_the_console_accepts_no_run_token(api: Api) -> None:
    _, token = await _run_with_token(api)
    assert await _status(api, token) == 200
    created = await api.http.post(
        "/v1/runs", json={}, headers=bearer(sign(console_claims("north", "acme")))
    )
    assert created.status_code == 201
    assert "run_token" not in created.json()
    forged = sign(claims_of(token), run_id=created.json()["run_id"])
    assert await _status(api, forged) == 401


@pytest.mark.parametrize(
    "claim", ["org_id", "tenant_id", "run_id", "jti", "exp", "aud"]
)
async def test_run_token_needs_every_claim(api: Api, claim: str) -> None:
    _, token = await _run_with_token(api)
    claims = claims_of(token)
    assert await _status(api, sign(claims)) == 200
    assert await _status(api, sign(claims, **{claim: None})) == 401
    if claim != "exp":
        assert await _status(api, sign(claims, **{claim: 7})) == 401

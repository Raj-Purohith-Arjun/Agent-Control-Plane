"""The organization comes only from a required, well-formed `org_id` JWT claim."""

import subprocess
import sys
import time
from collections.abc import AsyncGenerator
from pathlib import Path

import fakeredis.aioredis
import jwt
import pytest
from api.app import app, get_redis
from httpx import ASGITransport, AsyncClient, Response

SECRET = "test-jwt-secret-with-at-least-32-bytes"
ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[AsyncClient, None]:
    monkeypatch.setenv("JWT_SECRET", SECRET)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    app.dependency_overrides[get_redis] = lambda: redis
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            yield http
    finally:
        app.dependency_overrides.clear()
        await redis.aclose()


def _auth(secret: str = SECRET, **claims: object) -> dict[str, str]:
    payload = {
        "aud": "acp-console",
        "sub": "acme",
        "tenant_id": "acme",
        "scopes": ["runs:read", "runs:write"],
        "exp": int(time.time()) + 3600,
        **claims,
    }
    token = jwt.encode(payload, secret, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


async def _assert_same_as_bad_signature(client: AsyncClient, got: Response) -> None:
    forged = await client.get(
        "/v1/runs", headers=_auth("another-secret-with-at-least-32-bytes", org_id="n")
    )
    assert got.status_code == forged.status_code == 401
    assert got.json() == forged.json()
    assert got.headers["WWW-Authenticate"] == forged.headers["WWW-Authenticate"]


async def test_token_with_an_org_id_is_accepted(client: AsyncClient) -> None:
    created = await client.post("/v1/runs", json={}, headers=_auth(org_id="north"))
    assert created.status_code == 201
    assert created.json()["org_id"] == "north"
    assert created.json()["tenant_id"] == "acme"


async def test_token_missing_org_id_returns_401(client: AsyncClient) -> None:
    response = await client.get("/v1/runs", headers=_auth())
    await _assert_same_as_bad_signature(client, response)


@pytest.mark.parametrize(
    "org_id",
    ["", "a:b", "a}", "{a}", "a b", "a*", "a\n", "x" * 65, None, 7, True, ["a"], {}],
)
async def test_token_with_malformed_org_id_returns_401(
    client: AsyncClient, org_id: object
) -> None:
    response = await client.get("/v1/runs", headers=_auth(org_id=org_id))
    await _assert_same_as_bad_signature(client, response)


async def test_request_cannot_choose_its_own_org(client: AsyncClient) -> None:
    north = _auth(org_id="north")
    in_body = await client.post("/v1/runs", json={"org_id": "south"}, headers=north)
    assert in_body.status_code == 422

    in_query = await client.post("/v1/runs?org_id=south", json={}, headers=north)
    assert in_query.json()["org_id"] == "north"
    south = await client.get("/v1/runs?org_id=north", headers=_auth(org_id="south"))
    assert south.json()["items"] == []


def test_dev_token_script_puts_demo_tenants_in_the_demo_org() -> None:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "dev_token.py")],
        env={"JWT_SECRET": SECRET},
        capture_output=True,
        text=True,
        check=True,
    )
    tokens = [line.split(": ")[1] for line in proc.stdout.splitlines()]
    claims = [
        jwt.decode(token, SECRET, algorithms=["HS256"], audience="acp-console")
        for token in tokens
    ]
    assert [(c["org_id"], c["tenant_id"]) for c in claims] == [
        ("demo", "acme"),
        ("demo", "globex"),
        ("demo", "initech"),
    ]

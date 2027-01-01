"""Shared helpers for the credential tests: an API on fakeredis, the CLI and raw JWTs."""

import contextlib
import importlib.util
import io
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import fakeredis.aioredis
import jwt
import pytest
from api.app import app, get_redis
from httpx import ASGITransport, AsyncClient

SECRET = "test-jwt-secret-with-at-least-32-bytes"
CLI_PATH = Path(__file__).resolve().parents[3] / "scripts" / "org_key.py"


@dataclass
class Api:
    http: AsyncClient
    redis: fakeredis.aioredis.FakeRedis


@asynccontextmanager
async def open_api(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[Api, None]:
    monkeypatch.setenv("JWT_SECRET", SECRET)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    app.dependency_overrides[get_redis] = lambda: redis
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as http:
            yield Api(http, redis)
    finally:
        app.dependency_overrides.clear()
        await redis.aclose()


async def cli(redis: fakeredis.aioredis.FakeRedis, *argv: str) -> tuple[int, str, str]:
    """Run scripts/org_key.py in-process; return its exit code, stdout and stderr."""
    spec = importlib.util.spec_from_file_location("org_key_cli", CLI_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = await module.run(list(argv), redis)
    return code, out.getvalue(), err.getvalue()


async def new_org_key(api: Api, org_id: str) -> str:
    code, out, _ = await cli(api.redis, "create", "--org", org_id)
    assert code == 0
    return out.strip()


def bearer(credential: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {credential}"}


def sign(claims: dict[str, Any], **changes: Any) -> str:
    """Sign claims as the API would. A change to None removes the claim."""
    merged = {"exp": int(time.time()) + 600, **claims, **changes}
    payload = {name: value for name, value in merged.items() if value is not None}
    return jwt.encode(payload, SECRET, algorithm="HS256")


def console_claims(org_id: str = "north", tenant_id: str = "acme") -> dict[str, Any]:
    return {
        "aud": "acp-console",
        "sub": tenant_id,
        "org_id": org_id,
        "tenant_id": tenant_id,
        "scopes": ["runs:read", "runs:write"],
    }


def claims_of(token: str) -> dict[str, Any]:
    claims: dict[str, Any] = jwt.decode(token, options={"verify_signature": False})
    return claims


async def create_run(
    api: Api, key: str, tenant_id: str = "acme", **body: Any
) -> dict[str, Any]:
    response = await api.http.post(
        f"/v1/customers/{tenant_id}/runs", json=body, headers=bearer(key)
    )
    assert response.status_code == 201, response.text
    created: dict[str, Any] = response.json()
    return created

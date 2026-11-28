import base64
import json
import subprocess
import sys
import time
from pathlib import Path

import jwt
import pytest
from api.app import app, get_run_owner_lookup
from api.auth import mint_token
from httpx import ASGITransport, AsyncClient

SECRET = "test-jwt-secret-for-unit-tests"
ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _jwt_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JWT_SECRET", SECRET)


async def test_protected_route_requires_authorization_header() -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/v1/runs/run_1")

    assert response.status_code == 401


async def test_bad_signature_returns_401() -> None:
    token = mint_token(
        tenant_id="tenant_a",
        scopes=["runs:read"],
        secret="wrong-secret",
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/v1/runs/run_1",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 401


async def test_expired_token_returns_401() -> None:
    token = mint_token(
        tenant_id="tenant_a",
        scopes=["runs:read"],
        secret=SECRET,
        exp=int(time.time()) - 10,
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/v1/runs/run_1",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 401


async def test_missing_required_scope_returns_403() -> None:
    token = mint_token(
        tenant_id="tenant_a",
        scopes=["runs:write"],
        secret=SECRET,
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/v1/runs/run_1",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 403


async def test_cross_tenant_read_returns_404_not_403() -> None:
    async def lookup_owner(run_id: str) -> str | None:
        return "tenant_b" if run_id == "run_b" else None

    app.dependency_overrides[get_run_owner_lookup] = lambda: lookup_owner
    try:
        token = mint_token(
            tenant_id="tenant_a",
            scopes=["runs:read"],
            secret=SECRET,
        )
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(
                "/v1/runs/run_b",
                headers={"Authorization": f"Bearer {token}"},
            )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 404


def test_dev_token_script_mints_tokens_for_three_demo_tenants() -> None:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "dev_token.py")],
        env={"JWT_SECRET": SECRET},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert len(lines) == 3
    for line in lines:
        assert line.count(".") == 2


async def test_alg_none_token_returns_401() -> None:
    def _b64(obj: dict[str, object]) -> str:
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    header = _b64({"alg": "none", "typ": "JWT"})
    payload = _b64(
        {
            "sub": "tenant_a",
            "tenant_id": "tenant_a",
            "scopes": ["runs:read"],
            "exp": int(time.time()) + 3600,
        }
    )
    token = f"{header}.{payload}."
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/v1/runs/run_1",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 401


async def test_token_missing_exp_returns_401() -> None:
    token = jwt.encode(
        {
            "sub": "tenant_a",
            "tenant_id": "tenant_a",
            "scopes": ["runs:read"],
        },
        SECRET,
        algorithm="HS256",
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/v1/runs/run_1",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 401


async def test_token_with_unsafe_tenant_id_returns_401() -> None:
    token = jwt.encode(
        {
            "sub": "acme:evil",
            "tenant_id": "acme:evil",
            "scopes": ["runs:read"],
            "exp": int(time.time()) + 3600,
        },
        SECRET,
        algorithm="HS256",
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/v1/runs/run_1",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 401

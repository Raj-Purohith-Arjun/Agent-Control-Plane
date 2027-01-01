"""Weak HS256 secrets are rejected at startup, per request and by dev_token.py."""

import subprocess
import sys
from pathlib import Path

import pytest
from api.app import app
from api.auth import mint_token
from httpx import ASGITransport, AsyncClient

ROOT = Path(__file__).resolve().parents[3]
WEAK = ["", "   ", "short-secret", "x" * 31]


@pytest.mark.parametrize("secret", WEAK)
async def test_startup_rejects_weak_secret(
    monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    monkeypatch.setenv("JWT_SECRET", secret)
    with pytest.raises(ValueError, match="RFC 7518"):
        async with app.router.lifespan_context(app):
            pass


async def test_startup_rejects_unset_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JWT_SECRET", raising=False)
    with pytest.raises(ValueError, match="RFC 7518"):
        async with app.router.lifespan_context(app):
            pass


@pytest.mark.parametrize("secret", ["x" * 32, "é" * 16], ids=["ascii", "multibyte"])
async def test_startup_accepts_32_bytes(
    monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    monkeypatch.setenv("JWT_SECRET", secret)
    monkeypatch.setenv("RUN_WORKER_IN_PROCESS", "0")
    async with app.router.lifespan_context(app):
        pass


async def test_request_is_refused_when_secret_is_weak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Covers servers that run without lifespan events.
    monkeypatch.setenv("JWT_SECRET", "short-secret")
    token = mint_token(
        org_id="org_1", tenant_id="acme", scopes=["runs:read"], secret="y" * 32
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/v1/runs/run_1", headers={"Authorization": f"Bearer {token}"}
        )

    assert response.status_code == 500
    assert "short-secret" not in response.text


@pytest.mark.parametrize("secret", WEAK)
def test_dev_token_script_rejects_weak_secret(secret: str) -> None:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "dev_token.py")],
        env={"JWT_SECRET": secret},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert "RFC 7518" in proc.stderr
    assert proc.stdout == ""
    assert "short-secret" not in proc.stderr

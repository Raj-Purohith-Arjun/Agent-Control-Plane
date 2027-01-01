"""HS256 JWT authentication and tenant context dependencies."""

import os
import time
from collections.abc import Callable, Sequence
from typing import Annotated, Any

import jwt
from contracts import validate_jwt_secret
from contracts._types import ContractModel, SafeId
from fastapi import Depends, Header, HTTPException, status
from pydantic import ValidationError


class TenantContext(ContractModel):
    org_id: SafeId
    tenant_id: SafeId
    scopes: tuple[str, ...] = ()


def mint_token(
    *,
    org_id: str,
    tenant_id: str,
    scopes: Sequence[str],
    secret: str,
    exp: int | None = None,
    ttl_s: int = 3600,
) -> str:
    """Mint an HS256 JWT for an organization's tenant and scope list."""
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": tenant_id,
        "org_id": org_id,
        "tenant_id": tenant_id,
        "scopes": list(scopes),
        "iat": now,
        "exp": now + ttl_s if exp is None else exp,
    }
    return jwt.encode(payload, secret, algorithm="HS256")


def decode_token(token: str, secret: str) -> TenantContext:
    """Verify an HS256 JWT and extract TenantContext, raising 401 on any failure."""
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="invalid or expired token",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload: Any = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            options={"require": ["exp"]},
        )
    except jwt.PyJWTError as exc:
        raise unauthorized from exc

    if not isinstance(payload, dict):
        raise unauthorized

    raw_scopes = payload.get("scopes", [])
    if not isinstance(raw_scopes, list) or not all(
        isinstance(s, str) for s in raw_scopes
    ):
        raise unauthorized

    raw_org = payload.get("org_id")
    raw_tenant = payload.get("tenant_id")
    if not isinstance(raw_org, str) or not isinstance(raw_tenant, str):
        raise unauthorized

    try:
        return TenantContext(
            org_id=raw_org,
            tenant_id=raw_tenant,
            scopes=tuple(raw_scopes),
        )
    except ValidationError as exc:
        raise unauthorized from exc


def load_jwt_secret() -> str:
    """Return JWT_SECRET, raising ValueError if it is too weak for HS256."""
    return validate_jwt_secret(os.getenv("JWT_SECRET", ""))


def _get_jwt_secret() -> str:
    # Startup already checks this; re-check for servers run without lifespan.
    try:
        return load_jwt_secret()
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="JWT_SECRET is not configured",
        ) from exc


def get_tenant_context(
    authorization: Annotated[str | None, Header()] = None,
) -> TenantContext:
    """FastAPI dependency extracting and verifying the caller's TenantContext."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return decode_token(token, _get_jwt_secret())


def require_scope(scope: str) -> Callable[..., TenantContext]:
    """Return a FastAPI dependency that enforces a required scope."""

    def _dependency(
        tenant: Annotated[TenantContext, Depends(get_tenant_context)],
    ) -> TenantContext:
        if scope not in tenant.scopes:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"missing required scope: {scope}",
            )
        return tenant

    return _dependency

"""Console token and organization key authentication (ADR 0007).

Run tokens are in `run_tokens.py`. Each route accepts one type of credential.
"""

import os
import time
from collections.abc import Callable, Sequence
from typing import Annotated, Any, Literal

import jwt
from contracts import validate_jwt_secret
from contracts._types import ContractModel, SafeId
from fastapi import Depends, Header, HTTPException, status
from pydantic import ValidationError

from api.deps import get_org_key_store
from api.org_keys import OrgKeyStore

CONSOLE_AUDIENCE = "acp-console"


class TenantContext(ContractModel):
    org_id: SafeId
    tenant_id: SafeId
    credential: Literal["console", "org_key"]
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
    """Mint a console token for an organization's tenant and scope list."""
    now = int(time.time())
    payload: dict[str, Any] = {
        "aud": CONSOLE_AUDIENCE,
        "sub": tenant_id,
        "org_id": org_id,
        "tenant_id": tenant_id,
        "scopes": list(scopes),
        "iat": now,
        "exp": now + ttl_s if exp is None else exp,
    }
    return jwt.encode(payload, secret, algorithm="HS256")


def unauthorized(detail: str = "invalid or expired token") -> HTTPException:
    """Return a 401. `detail` must never contain any part of the credential."""
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def decode_claims(token: str, secret: str, audience: str) -> dict[str, Any]:
    """Verify an HS256 JWT made for exactly one audience, raising 401 otherwise."""
    try:
        payload: Any = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            audience=audience,
            # Strict: a token that lists several audiences would pass as every type.
            options={"require": ["exp", "aud"], "strict_aud": True},
        )
    except jwt.PyJWTError as exc:
        raise unauthorized() from exc

    if not isinstance(payload, dict):
        raise unauthorized()
    return payload


def decode_token(token: str, secret: str) -> TenantContext:
    """Verify a console token and extract TenantContext, raising 401 on any failure."""
    payload = decode_claims(token, secret, CONSOLE_AUDIENCE)
    raw_scopes = payload.get("scopes", [])
    if not isinstance(raw_scopes, list) or not all(
        isinstance(s, str) for s in raw_scopes
    ):
        raise unauthorized()

    raw_org = payload.get("org_id")
    raw_tenant = payload.get("tenant_id")
    if not isinstance(raw_org, str) or not isinstance(raw_tenant, str):
        raise unauthorized()

    try:
        return TenantContext(
            org_id=raw_org,
            tenant_id=raw_tenant,
            credential="console",
            scopes=tuple(raw_scopes),
        )
    except ValidationError as exc:
        raise unauthorized() from exc


def load_jwt_secret() -> str:
    """Return JWT_SECRET, raising ValueError if it is too weak for HS256."""
    return validate_jwt_secret(os.getenv("JWT_SECRET", ""))


def get_jwt_secret() -> str:
    # Startup already checks this; re-check for servers run without lifespan.
    try:
        return load_jwt_secret()
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="JWT_SECRET is not configured",
        ) from exc


def get_bearer(
    authorization: Annotated[str | None, Header()] = None,
) -> str:
    """FastAPI dependency returning the unverified bearer credential."""
    if not authorization or not authorization.startswith("Bearer "):
        raise unauthorized("missing bearer token")
    credential = authorization.removeprefix("Bearer ").strip()
    if not credential:
        raise unauthorized("missing bearer token")
    return credential


def get_tenant_context(
    token: Annotated[str, Depends(get_bearer)],
) -> TenantContext:
    """FastAPI dependency verifying a console token."""
    return decode_token(token, get_jwt_secret())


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


async def get_key_org(
    key: Annotated[str, Depends(get_bearer)],
    store: Annotated[OrgKeyStore, Depends(get_org_key_store)],
) -> str:
    """FastAPI dependency returning the organization of a live organization key."""
    org_id = await store.authenticate(key)
    if org_id is None:
        raise unauthorized("invalid or revoked organization key")
    return org_id


def get_customer_context(
    tenant_id: SafeId, org_id: Annotated[str, Depends(get_key_org)]
) -> TenantContext:
    """FastAPI dependency pairing the path's customer with the key's organization."""
    return TenantContext(org_id=org_id, tenant_id=tenant_id, credential="org_key")

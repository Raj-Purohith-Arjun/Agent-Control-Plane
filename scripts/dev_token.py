"""Mint HS256 dev JWTs for 3 demo tenants using JWT_SECRET."""

import os
import sys
import time

import jwt
from contracts import validate_jwt_secret

DEMO_ORG = "demo"
DEMO_TENANTS = ("acme", "globex", "initech")
DEFAULT_SCOPES = ["runs:read", "runs:write"]


def mint_hs256(tenant_id: str, secret: str, ttl_s: int = 86400) -> str:
    now = int(time.time())
    payload = {
        "aud": "acp-console",
        "sub": tenant_id,
        "org_id": DEMO_ORG,
        "tenant_id": tenant_id,
        "scopes": DEFAULT_SCOPES,
        "iat": now,
        "exp": now + ttl_s,
    }
    return jwt.encode(payload, secret, algorithm="HS256")


def main() -> int:
    try:
        secret = validate_jwt_secret(os.getenv("JWT_SECRET", ""))
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 1
    for tenant in DEMO_TENANTS:
        print(f"{tenant}: {mint_hs256(tenant, secret)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

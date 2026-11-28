"""Mint HS256 dev JWTs for 3 demo tenants using JWT_SECRET."""

import base64
import hashlib
import hmac
import json
import os
import sys
import time

DEMO_TENANTS = ("acme", "globex", "initech")
DEFAULT_SCOPES = ["runs:read", "runs:write"]


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def mint_hs256(tenant_id: str, secret: str, ttl_s: int = 86400) -> str:
    now = int(time.time())
    header = _b64url(
        json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode()
    )
    payload = _b64url(
        json.dumps(
            {
                "sub": tenant_id,
                "tenant_id": tenant_id,
                "scopes": DEFAULT_SCOPES,
                "iat": now,
                "exp": now + ttl_s,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header}.{payload}"
    sig = _b64url(
        hmac.new(
            secret.encode("utf-8"), signing_input.encode("ascii"), hashlib.sha256
        ).digest()
    )
    return f"{signing_input}.{sig}"


def main() -> int:
    secret = os.getenv("JWT_SECRET", "").strip()
    if not secret:
        print("JWT_SECRET must be set", file=sys.stderr)
        return 1
    for tenant in DEMO_TENANTS:
        print(f"{tenant}: {mint_hs256(tenant, secret)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""The single rule for an acceptable HS256 signing secret."""

# RFC 7518 section 3.2: an HS256 key must be at least as long as the hash output.
MIN_JWT_SECRET_BYTES = 32


def validate_jwt_secret(raw: str) -> str:
    """Return the stripped secret, or raise ValueError without echoing it."""
    secret = raw.strip()
    if len(secret.encode("utf-8")) < MIN_JWT_SECRET_BYTES:
        problem = "is too short" if secret else "is empty or unset"
        raise ValueError(
            f"JWT_SECRET {problem}: HS256 needs at least {MIN_JWT_SECRET_BYTES} "
            "bytes (RFC 7518 section 3.2). Generate one with: "
            'python -c "import secrets; print(secrets.token_hex(32))"'
        )
    return secret

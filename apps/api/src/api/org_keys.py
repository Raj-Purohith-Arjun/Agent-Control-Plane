"""Organization API keys: format, hashed storage and lookup (ADR 0007)."""

import hashlib
import re
import secrets
from typing import Any
from uuid import uuid4

from contracts import keys
from contracts._types import ContractModel, SafeId, UtcDatetime, utc_now
from redis.asyncio import Redis

# The secret has a fixed length, so an org_id that contains `_` is still unambiguous.
_KEY_FORMAT = re.compile(r"acp_sk_([A-Za-z0-9_-]{1,64})_[A-Za-z0-9_-]{43}")


class OrgKeyRecord(ContractModel):
    """What is stored about a key. The key itself never is."""

    key_id: SafeId
    created_at: UtcDatetime
    revoked_at: UtcDatetime | None = None


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class OrgKeyStore:
    """Redis storage for organization API keys."""

    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def create(self, org_id: str) -> tuple[str, OrgKeyRecord]:
        """Return a new key and its record. The key cannot be read back later."""
        key = f"acp_sk_{org_id}_{secrets.token_urlsafe(32)}"
        digest = _digest(key)
        record = OrgKeyRecord(key_id=f"key_{uuid4().hex[:24]}", created_at=utc_now())
        fields: dict[Any, Any] = record.model_dump(mode="json", exclude_none=True)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.hset(keys.org_api_key(org_id, digest), mapping=fields)
            pipe.hset(keys.org_api_key_index(org_id), record.key_id, digest)
            await pipe.execute()
        return key, record

    async def list_keys(self, org_id: str) -> list[OrgKeyRecord]:
        """Return the organization's keys, revoked ones included, oldest first."""
        digests = await self.redis.hvals(keys.org_api_key_index(org_id))  # type: ignore[misc]
        records = [await self._record(org_id, str(digest)) for digest in digests]
        return sorted((r for r in records if r), key=lambda r: r.created_at)

    async def revoke(self, org_id: str, key_id: str) -> bool:
        """Revoke a key; return False if the organization has no such key."""
        digest = await self.redis.hget(keys.org_api_key_index(org_id), key_id)  # type: ignore[misc]
        if digest is None:
            return False
        # HSETNX keeps the first revocation time when a key is revoked again.
        await self.redis.hsetnx(  # type: ignore[misc]
            keys.org_api_key(org_id, str(digest)), "revoked_at", utc_now().isoformat()
        )
        return True

    async def authenticate(self, key: str) -> str | None:
        """Return the key's organization, or None unless it exists and is not revoked."""
        match = _KEY_FORMAT.fullmatch(key)
        if match is None:
            return None
        org_id = match[1]
        record = await self._record(org_id, _digest(key))
        return org_id if record is not None and record.revoked_at is None else None

    async def _record(self, org_id: str, digest: str) -> OrgKeyRecord | None:
        raw = await self.redis.hgetall(keys.org_api_key(org_id, digest))  # type: ignore[misc]
        return OrgKeyRecord.model_validate(raw) if raw else None

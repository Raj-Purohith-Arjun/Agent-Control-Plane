"""FastAPI dependency providers for Redis and domain stores."""

import os
from collections.abc import AsyncGenerator
from typing import Annotated

from fastapi import Depends
from redis.asyncio import Redis, from_url

from api.config import ApiSettings
from api.events import EventStore
from api.org_keys import OrgKeyStore
from api.quotas import QuotaEnforcer, QuotaLimits
from api.runs import RunStore


async def get_redis() -> AsyncGenerator[Redis, None]:
    settings = ApiSettings(redis_url=os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    redis = from_url(settings.redis_url, decode_responses=True)
    try:
        yield redis
    finally:
        await redis.aclose()


def get_run_store(redis: Annotated[Redis, Depends(get_redis)]) -> RunStore:
    return RunStore(redis)


def get_org_key_store(redis: Annotated[Redis, Depends(get_redis)]) -> OrgKeyStore:
    return OrgKeyStore(redis)


def get_event_store(redis: Annotated[Redis, Depends(get_redis)]) -> EventStore:
    return EventStore(redis)


def get_quota_enforcer(redis: Annotated[Redis, Depends(get_redis)]) -> QuotaEnforcer:
    limits = QuotaLimits(
        max_runs_per_hour=int(os.getenv("MAX_RUNS_PER_HOUR", "100")),
        max_tokens_per_hour=int(os.getenv("MAX_TOKENS_PER_HOUR", "100000")),
    )
    return QuotaEnforcer(redis, limits=limits)

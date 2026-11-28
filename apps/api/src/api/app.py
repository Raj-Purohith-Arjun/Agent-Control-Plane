import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Annotated

from contracts import HealthzResponse
from fastapi import Depends, FastAPI, HTTPException, Response, status
from redis.asyncio import Redis, from_url
from redis.exceptions import RedisError

from api.auth import TenantContext, require_scope
from api.config import ApiSettings

app = FastAPI(title="multi-tenant-api")

RunOwnerLookup = Callable[[str], Awaitable[str | None]]


async def get_redis() -> AsyncGenerator[Redis, None]:
    settings = ApiSettings(redis_url=os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    redis = from_url(settings.redis_url, decode_responses=True)
    try:
        yield redis
    finally:
        await redis.aclose()


def get_run_owner_lookup() -> RunOwnerLookup:
    """Placeholder run-ownership lookup until S6 wires Redis-backed RunState."""

    async def _lookup(_run_id: str) -> str | None:
        return None

    return _lookup


@app.get("/healthz", response_model=HealthzResponse)
async def healthz(
    response: Response, redis: Annotated[Redis, Depends(get_redis)]
) -> HealthzResponse:
    try:
        redis_ok = await redis.ping()
    except (RedisError, RuntimeError):
        redis_ok = False

    if not redis_ok:
        response.status_code = 503
        return HealthzResponse(status="degraded", redis="down")
    return HealthzResponse(status="ok", redis="ok")


@app.get("/v1/runs/{run_id}")
async def get_run(
    run_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("runs:read"))],
    lookup_owner: Annotated[RunOwnerLookup, Depends(get_run_owner_lookup)],
) -> dict[str, str]:
    owner = await lookup_owner(run_id)
    if owner != tenant.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="run not found",
        )
    return {"run_id": run_id, "tenant_id": tenant.tenant_id}

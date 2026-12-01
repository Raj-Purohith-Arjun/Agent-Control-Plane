"""Health check router."""

from typing import Annotated

from contracts import HealthzResponse
from fastapi import APIRouter, Depends, Response
from redis.asyncio import Redis
from redis.exceptions import RedisError

from api.deps import get_redis

router = APIRouter()


@router.get("/healthz", response_model=HealthzResponse)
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

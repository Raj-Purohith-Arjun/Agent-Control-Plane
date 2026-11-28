import os
from collections.abc import AsyncGenerator
from typing import Annotated

from contracts import HealthzResponse, RunConfig, RunState
from fastapi import (
    Body,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Response,
    status,
)
from redis.asyncio import Redis, from_url
from redis.exceptions import RedisError

from api.auth import TenantContext, require_scope
from api.config import ApiSettings
from api.runs import RunListPage, RunNotFoundError, RunStore, StaleVersionError

app = FastAPI(title="multi-tenant-api")


async def get_redis() -> AsyncGenerator[Redis, None]:
    settings = ApiSettings(redis_url=os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    redis = from_url(settings.redis_url, decode_responses=True)
    try:
        yield redis
    finally:
        await redis.aclose()


def get_run_store(redis: Annotated[Redis, Depends(get_redis)]) -> RunStore:
    return RunStore(redis)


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


@app.post("/v1/runs", response_model=RunState, status_code=status.HTTP_201_CREATED)
async def create_run(
    response: Response,
    tenant: Annotated[TenantContext, Depends(require_scope("runs:write"))],
    store: Annotated[RunStore, Depends(get_run_store)],
    config: Annotated[RunConfig | None, Body()] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> RunState:
    state, created = await store.create_run(
        tenant.tenant_id,
        config if config is not None else RunConfig(),
        idempotency_header=idempotency_key,
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return state


@app.get("/v1/runs", response_model=RunListPage)
async def list_runs(
    tenant: Annotated[TenantContext, Depends(require_scope("runs:read"))],
    store: Annotated[RunStore, Depends(get_run_store)],
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> RunListPage:
    try:
        return await store.list_runs(tenant.tenant_id, cursor=cursor, limit=limit)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="invalid cursor",
        ) from exc


@app.get("/v1/runs/{run_id}", response_model=RunState)
async def get_run(
    run_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("runs:read"))],
    store: Annotated[RunStore, Depends(get_run_store)],
) -> RunState:
    try:
        return await store.get_run(tenant.tenant_id, run_id)
    except RunNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="run not found",
        ) from exc


@app.post("/v1/runs/{run_id}/cancel", response_model=RunState)
async def cancel_run(
    run_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("runs:write"))],
    store: Annotated[RunStore, Depends(get_run_store)],
) -> RunState:
    try:
        return await store.cancel_run(tenant.tenant_id, run_id)
    except RunNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="run not found",
        ) from exc
    except StaleVersionError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="concurrent modification",
        ) from exc

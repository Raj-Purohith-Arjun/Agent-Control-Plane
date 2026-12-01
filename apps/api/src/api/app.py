import asyncio
import contextlib
import os
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from contracts import HaltReason, HealthzResponse, RunConfig, RunState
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
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from redis.asyncio import Redis, from_url
from redis.exceptions import RedisError
from worker.replay import (
    ReplayIntegrityError,
    ReplayMismatchError,
    ReplayReport,
    replay_run,
)

from api.auth import TenantContext, load_jwt_secret, require_scope
from api.config import ApiSettings
from api.events import EventPage, EventStore, format_sse
from api.in_process_worker import notify_run_queued, run_in_process_worker
from api.quotas import QuotaEnforcer, QuotaExceededError, QuotaLimits
from api.runs import RunListPage, RunNotFoundError, RunStore, StaleVersionError


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    load_jwt_secret()  # fail startup rather than accept forgeable tokens
    if os.getenv("RUN_WORKER_IN_PROCESS", "0").strip() != "1":
        yield
        return
    stop_event = asyncio.Event()
    worker_task = asyncio.create_task(run_in_process_worker(stop_event))
    try:
        yield
    finally:
        stop_event.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(worker_task, timeout=5.0)


app = FastAPI(title="multi-tenant-api", lifespan=lifespan)

_cors_origins = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", "http://localhost:3000").split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "Idempotency-Key",
        "Last-Event-ID",
    ],
)


async def get_redis() -> AsyncGenerator[Redis, None]:
    settings = ApiSettings(redis_url=os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    redis = from_url(settings.redis_url, decode_responses=True)
    try:
        yield redis
    finally:
        await redis.aclose()


def get_run_store(redis: Annotated[Redis, Depends(get_redis)]) -> RunStore:
    return RunStore(redis)


def get_event_store(redis: Annotated[Redis, Depends(get_redis)]) -> EventStore:
    return EventStore(redis)


def get_quota_enforcer(redis: Annotated[Redis, Depends(get_redis)]) -> QuotaEnforcer:
    limits = QuotaLimits(
        max_runs_per_hour=int(os.getenv("MAX_RUNS_PER_HOUR", "100")),
        max_tokens_per_hour=int(os.getenv("MAX_TOKENS_PER_HOUR", "100000")),
    )
    return QuotaEnforcer(redis, limits=limits)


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
    events: Annotated[EventStore, Depends(get_event_store)],
    quotas: Annotated[QuotaEnforcer, Depends(get_quota_enforcer)],
    config: Annotated[RunConfig | None, Body()] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> RunState:
    if idempotency_key is not None:
        existing = await store.find_idempotent_run(tenant.tenant_id, idempotency_key)
        if existing is not None:
            response.status_code = status.HTTP_200_OK
            return existing

    try:
        await quotas.check_and_consume_run(tenant.tenant_id)
    except QuotaExceededError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=exc.reason,
            headers={"Retry-After": str(exc.retry_after)},
        ) from exc

    state, created = await store.create_run(
        tenant.tenant_id,
        config if config is not None else RunConfig(),
        idempotency_header=idempotency_key,
    )
    if created:
        await events.append_event(tenant.tenant_id, state.run_id, "run.queued")
        notify_run_queued()
    else:
        await quotas.refund_run(tenant.tenant_id)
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
    events: Annotated[EventStore, Depends(get_event_store)],
) -> RunState:
    try:
        state = await store.cancel_run(tenant.tenant_id, run_id)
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
    await events.append_event(
        tenant.tenant_id,
        state.run_id,
        "run.cancelled",
        {"halt_reason": HaltReason.CANCELLED.value},
    )
    return state


@app.get("/v1/runs/{run_id}/events", response_model=EventPage)
async def list_run_events(
    run_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("runs:read"))],
    store: Annotated[RunStore, Depends(get_run_store)],
    events: Annotated[EventStore, Depends(get_event_store)],
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> EventPage:
    try:
        await store.get_run(tenant.tenant_id, run_id)
    except RunNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="run not found",
        ) from exc
    return await events.list_events(
        tenant.tenant_id, run_id, after_seq=after_seq, limit=limit
    )


@app.get("/v1/runs/{run_id}/stream")
async def stream_run_events(
    run_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("runs:read"))],
    store: Annotated[RunStore, Depends(get_run_store)],
    events: Annotated[EventStore, Depends(get_event_store)],
    after_seq: Annotated[int, Query(ge=0)] = 0,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> StreamingResponse:
    try:
        await store.get_run(tenant.tenant_id, run_id)
    except RunNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="run not found",
        ) from exc

    resume_from = after_seq
    if last_event_id is not None and last_event_id.strip() != "":
        try:
            resume_from = int(last_event_id.strip())
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="invalid Last-Event-ID",
            ) from exc
        if resume_from < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="invalid Last-Event-ID",
            )

    async def _event_stream() -> AsyncIterator[str]:
        async for event in events.stream_events(
            tenant.tenant_id, run_id, after_seq=resume_from
        ):
            yield format_sse(event)

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/v1/runs/{run_id}/replay", response_model=ReplayReport)
async def replay_run_endpoint(
    run_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("runs:write"))],
    store: Annotated[RunStore, Depends(get_run_store)],
) -> ReplayReport:
    try:
        await store.get_run(tenant.tenant_id, run_id)
    except RunNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="run not found",
        ) from exc
    try:
        return await replay_run(store.redis, tenant.tenant_id, run_id)
    except (ReplayIntegrityError, ReplayMismatchError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

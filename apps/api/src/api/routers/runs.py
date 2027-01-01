"""Run lifecycle, event streaming, and replay router."""

from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Annotated

from contracts import HaltReason, RunConfig, RunState
from fastapi import (
    APIRouter,
    Body,
    Depends,
    Header,
    HTTPException,
    Query,
    Response,
    status,
)
from fastapi.responses import StreamingResponse
from pydantic import Field
from worker.events import EventStreamClosedError
from worker.replay import (
    ReplayIntegrityError,
    ReplayMismatchError,
    ReplayReport,
    replay_run,
)

from api.auth import TenantContext, require_scope
from api.deps import get_event_store, get_quota_enforcer, get_run_store
from api.events import EventPage, EventStore, format_sse
from api.in_process_worker import notify_run_queued
from api.quotas import QuotaEnforcer, QuotaExceededError
from api.runs import (
    RunListPage,
    RunNotFoundError,
    RunStore,
    RunTerminalError,
    StaleVersionError,
)

router = APIRouter(prefix="/v1/runs")


class CreateRunRequest(RunConfig):
    """Run creation payload extending RunConfig with an optional prompt."""

    prompt: str | None = Field(default=None, min_length=1)


@router.post("", response_model=RunState, status_code=status.HTTP_201_CREATED)
async def create_run(
    response: Response,
    tenant: Annotated[TenantContext, Depends(require_scope("runs:write"))],
    store: Annotated[RunStore, Depends(get_run_store)],
    events: Annotated[EventStore, Depends(get_event_store)],
    quotas: Annotated[QuotaEnforcer, Depends(get_quota_enforcer)],
    body: Annotated[CreateRunRequest | None, Body()] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> RunState:
    if idempotency_key is not None:
        existing = await store.find_idempotent_run(
            tenant.org_id, tenant.tenant_id, idempotency_key
        )
        if existing is not None:
            response.status_code = status.HTTP_200_OK
            return existing

    try:
        await quotas.check_and_consume_run(tenant.org_id, tenant.tenant_id)
    except QuotaExceededError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=exc.reason,
            headers={"Retry-After": str(exc.retry_after)},
        ) from exc

    config = (
        RunConfig(**body.model_dump(exclude={"prompt"}))
        if body is not None
        else RunConfig()
    )
    state, created = await store.create_run(
        tenant.org_id,
        tenant.tenant_id,
        config,
        idempotency_header=idempotency_key,
        prompt=body.prompt if body is not None else None,
    )
    if created:
        await events.append_event(
            tenant.org_id, tenant.tenant_id, state.run_id, "run.queued"
        )
        notify_run_queued()
    else:
        await quotas.refund_run(tenant.org_id, tenant.tenant_id)
        response.status_code = status.HTTP_200_OK
    return state


@router.get("", response_model=RunListPage)
async def list_runs(
    tenant: Annotated[TenantContext, Depends(require_scope("runs:read"))],
    store: Annotated[RunStore, Depends(get_run_store)],
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> RunListPage:
    try:
        return await store.list_runs(
            tenant.org_id, tenant.tenant_id, cursor=cursor, limit=limit
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="invalid cursor",
        ) from exc


@router.get("/{run_id}", response_model=RunState)
async def get_run(
    run_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("runs:read"))],
    store: Annotated[RunStore, Depends(get_run_store)],
) -> RunState:
    try:
        return await store.get_run(tenant.org_id, tenant.tenant_id, run_id)
    except RunNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="run not found",
        ) from exc


@router.post("/{run_id}/cancel", response_model=RunState)
async def cancel_run(
    run_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("runs:write"))],
    store: Annotated[RunStore, Depends(get_run_store)],
    events: Annotated[EventStore, Depends(get_event_store)],
) -> RunState:
    try:
        state, changed = await store.cancel_run_with_status(
            tenant.org_id, tenant.tenant_id, run_id
        )
    except RunNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="run not found",
        ) from exc
    except (StaleVersionError, RunTerminalError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc)
            if isinstance(exc, RunTerminalError)
            else "concurrent modification",
        ) from exc
    if changed:
        # A worker that saw the cancelled state may have logged it already.
        with suppress(EventStreamClosedError):
            await events.append_event(
                tenant.org_id,
                tenant.tenant_id,
                state.run_id,
                "run.cancelled",
                {"halt_reason": HaltReason.CANCELLED.value},
            )
    return state


@router.get("/{run_id}/events", response_model=EventPage)
async def list_run_events(
    run_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("runs:read"))],
    store: Annotated[RunStore, Depends(get_run_store)],
    events: Annotated[EventStore, Depends(get_event_store)],
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> EventPage:
    try:
        await store.get_run(tenant.org_id, tenant.tenant_id, run_id)
    except RunNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="run not found",
        ) from exc
    return await events.list_events(
        tenant.org_id, tenant.tenant_id, run_id, after_seq=after_seq, limit=limit
    )


@router.get("/{run_id}/stream")
async def stream_run_events(
    run_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("runs:read"))],
    store: Annotated[RunStore, Depends(get_run_store)],
    events: Annotated[EventStore, Depends(get_event_store)],
    after_seq: Annotated[int, Query(ge=0)] = 0,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
) -> StreamingResponse:
    try:
        await store.get_run(tenant.org_id, tenant.tenant_id, run_id)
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
            tenant.org_id, tenant.tenant_id, run_id, after_seq=resume_from
        ):
            yield format_sse(event)

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/{run_id}/replay", response_model=ReplayReport)
async def replay_run_endpoint(
    run_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("runs:write"))],
    store: Annotated[RunStore, Depends(get_run_store)],
) -> ReplayReport:
    try:
        await store.get_run(tenant.org_id, tenant.tenant_id, run_id)
    except RunNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="run not found",
        ) from exc
    try:
        return await replay_run(store.redis, tenant.org_id, tenant.tenant_id, run_id)
    except (ReplayIntegrityError, ReplayMismatchError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

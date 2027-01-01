"""Run lifecycle, event streaming, and replay router."""

from collections.abc import AsyncIterator
from typing import Annotated

from contracts import RunState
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
from worker.replay import (
    ReplayIntegrityError,
    ReplayMismatchError,
    ReplayReport,
    replay_run,
)

from api import run_actions
from api.auth import TenantContext, require_scope
from api.deps import get_event_store, get_quota_enforcer, get_run_store
from api.events import EventPage, EventStore, format_sse
from api.quotas import QuotaEnforcer
from api.run_actions import CreateRunRequest
from api.runs import RunListPage, RunNotFoundError, RunStore

router = APIRouter(prefix="/v1/runs")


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
    state, created = await run_actions.submit_run(
        tenant, store, events, quotas, body, idempotency_key
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return state


@router.get("", response_model=RunListPage)
async def list_runs(
    tenant: Annotated[TenantContext, Depends(require_scope("runs:read"))],
    store: Annotated[RunStore, Depends(get_run_store)],
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> RunListPage:
    return await run_actions.list_page(tenant, store, cursor, limit)


@router.get("/{run_id}", response_model=RunState)
async def get_run(
    run_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("runs:read"))],
    store: Annotated[RunStore, Depends(get_run_store)],
) -> RunState:
    return await run_actions.read_run(tenant, store, run_id)


@router.post("/{run_id}/cancel", response_model=RunState)
async def cancel_run(
    run_id: str,
    tenant: Annotated[TenantContext, Depends(require_scope("runs:write"))],
    store: Annotated[RunStore, Depends(get_run_store)],
    events: Annotated[EventStore, Depends(get_event_store)],
) -> RunState:
    return await run_actions.cancel(tenant, store, events, run_id)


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

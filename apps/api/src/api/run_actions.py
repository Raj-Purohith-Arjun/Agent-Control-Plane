"""Run operations shared by the console routes and the organization-key routes."""

from contextlib import suppress

from contracts import HaltReason, RunConfig, RunState
from fastapi import HTTPException, status
from pydantic import Field
from worker.events import EventStreamClosedError

from api.auth import TenantContext
from api.events import EventStore
from api.in_process_worker import notify_run_queued
from api.quotas import QuotaEnforcer, QuotaExceededError
from api.runs import (
    RunListPage,
    RunNotFoundError,
    RunStore,
    RunTerminalError,
    StaleVersionError,
)


class CreateRunRequest(RunConfig):
    """Run creation payload extending RunConfig with an optional prompt."""

    prompt: str | None = Field(default=None, min_length=1)


async def submit_run(
    tenant: TenantContext,
    store: RunStore,
    events: EventStore,
    quotas: QuotaEnforcer,
    body: CreateRunRequest | None,
    idempotency_key: str | None,
    run_token_jti: str | None = None,
) -> tuple[RunState, bool]:
    """Queue a run. The flag is False if the idempotency key already made one."""
    if idempotency_key is not None:
        # Console and organization-key callers pick keys without knowing of each other.
        idempotency_key = f"{tenant.credential}:{idempotency_key}"
        existing = await store.find_idempotent_run(
            tenant.org_id, tenant.tenant_id, idempotency_key
        )
        if existing is not None:
            return existing, False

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
        run_token_jti=run_token_jti,
    )
    if created:
        await events.append_event(
            tenant.org_id, tenant.tenant_id, state.run_id, "run.queued"
        )
        notify_run_queued()
    else:
        await quotas.refund_run(tenant.org_id, tenant.tenant_id)
    return state, created


async def list_page(
    tenant: TenantContext, store: RunStore, cursor: str | None, limit: int
) -> RunListPage:
    """Return one page of the customer's runs; a malformed cursor is a 400."""
    try:
        return await store.list_runs(
            tenant.org_id, tenant.tenant_id, cursor=cursor, limit=limit
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="invalid cursor",
        ) from exc


async def read_run(tenant: TenantContext, store: RunStore, run_id: str) -> RunState:
    """Return the customer's run, or a 404 that does not say whose it is."""
    try:
        return await store.get_run(tenant.org_id, tenant.tenant_id, run_id)
    except RunNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="run not found",
        ) from exc


async def cancel(
    tenant: TenantContext, store: RunStore, events: EventStore, run_id: str
) -> RunState:
    """Cancel the customer's run and log it once."""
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

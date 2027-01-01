"""Runs of any customer of an organization, for callers with an organization key."""

from typing import Annotated
from uuid import uuid4

from contracts import RunState
from fastapi import APIRouter, Body, Depends, Header, Query, Response, status
from pydantic import Field

from api import run_actions
from api.auth import TenantContext, get_customer_context, get_jwt_secret
from api.deps import get_event_store, get_quota_enforcer, get_run_store
from api.events import EventStore
from api.quotas import QuotaEnforcer
from api.run_actions import CreateRunRequest
from api.run_tokens import mint_run_token
from api.runs import RunListPage, RunStore

router = APIRouter(prefix="/v1/customers/{tenant_id}/runs")

Customer = Annotated[TenantContext, Depends(get_customer_context)]


class CreatedRun(RunState):
    """A new run and its token, which no later response repeats."""

    run_token: str | None = Field(default=None, repr=False)


@router.post("", response_model=CreatedRun, status_code=status.HTTP_201_CREATED)
async def create_customer_run(
    response: Response,
    customer: Customer,
    store: Annotated[RunStore, Depends(get_run_store)],
    events: Annotated[EventStore, Depends(get_event_store)],
    quotas: Annotated[QuotaEnforcer, Depends(get_quota_enforcer)],
    secret: Annotated[str, Depends(get_jwt_secret)],
    body: Annotated[CreateRunRequest | None, Body()] = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> CreatedRun:
    jti = uuid4().hex
    run, created = await run_actions.submit_run(
        customer, store, events, quotas, body, idempotency_key, run_token_jti=jti
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    token = mint_run_token(run, jti, secret) if created else None
    return CreatedRun(**run.model_dump(), run_token=token)


@router.get("", response_model=RunListPage)
async def list_customer_runs(
    customer: Customer,
    store: Annotated[RunStore, Depends(get_run_store)],
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> RunListPage:
    return await run_actions.list_page(customer, store, cursor, limit)


@router.get("/{run_id}", response_model=RunState)
async def get_customer_run(
    run_id: str,
    customer: Customer,
    store: Annotated[RunStore, Depends(get_run_store)],
) -> RunState:
    return await run_actions.read_run(customer, store, run_id)


@router.post("/{run_id}/cancel", response_model=RunState)
async def cancel_customer_run(
    run_id: str,
    customer: Customer,
    store: Annotated[RunStore, Depends(get_run_store)],
    events: Annotated[EventStore, Depends(get_event_store)],
) -> RunState:
    return await run_actions.cancel(customer, store, events, run_id)

"""Run tokens: a JWT that reaches one run until the run ends (ADR 0007)."""

import hmac
from typing import Annotated

import jwt
from contracts import RunState
from contracts._types import SafeId
from fastapi import Depends, HTTPException, status
from pydantic import BaseModel, ValidationError
from worker.lifecycle import is_terminal

from api.auth import decode_claims, get_bearer, get_jwt_secret, unauthorized
from api.deps import get_run_store
from api.runs import RunNotFoundError, RunStore

RUN_AUDIENCE = "acp-run"
# Time past the run's wall-clock budget for the agent to report its result.
GRACE_S = 300


class _RunTokenClaims(BaseModel):
    org_id: SafeId
    tenant_id: SafeId
    run_id: SafeId
    jti: SafeId


def mint_run_token(run: RunState, jti: str, secret: str) -> str:
    """Mint the run's token. `jti` must be the one stored with the run."""
    claims = {
        "aud": RUN_AUDIENCE,
        "org_id": run.org_id,
        "tenant_id": run.tenant_id,
        "run_id": run.run_id,
        "jti": jti,
        "exp": int(run.created_at.timestamp()) + run.config.max_wall_clock_s + GRACE_S,
    }
    return jwt.encode(claims, secret, algorithm="HS256")


async def get_token_run(
    token: Annotated[str, Depends(get_bearer)],
    store: Annotated[RunStore, Depends(get_run_store)],
) -> RunState:
    """FastAPI dependency returning the live run that a run token belongs to."""
    payload = decode_claims(token, get_jwt_secret(), RUN_AUDIENCE)
    try:
        claims = _RunTokenClaims.model_validate(payload)
        scope = (claims.org_id, claims.tenant_id, claims.run_id)
        jti = await store.get_run_token_jti(*scope)
        if jti is None or not hmac.compare_digest(jti, claims.jti):
            raise unauthorized()
        run = await store.get_run(*scope)
    except (ValidationError, RunNotFoundError) as exc:
        raise unauthorized() from exc
    if is_terminal(run):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"run {run.run_id} is already {run.status.value}",
        )
    return run

"""The route for an agent that holds a run token."""

from typing import Annotated

from contracts import RunState
from fastapi import APIRouter, Depends

from api.run_tokens import get_token_run

router = APIRouter(prefix="/v1/run")


@router.get("", response_model=RunState)
async def get_own_run(run: Annotated[RunState, Depends(get_token_run)]) -> RunState:
    return run

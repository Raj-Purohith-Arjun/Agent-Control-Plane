"""FastAPI application entrypoint, lifespan, middleware, and router wiring."""

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from api.auth import load_jwt_secret
from api.deps import get_redis
from api.in_process_worker import run_in_process_worker
from api.routers.customers import router as customers_router
from api.routers.health import router as health_router
from api.routers.run_token import router as run_token_router
from api.routers.runs import router as runs_router

__all__ = ["app", "get_redis"]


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

app.include_router(health_router)
app.include_router(runs_router)
app.include_router(customers_router)
app.include_router(run_token_router)

"""In-process worker loop for free-tier single-process deployments (Render)."""

import asyncio
import contextlib
import os
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from contracts import keys
from redis.asyncio import Redis, from_url
from worker.llm import get_llm_client
from worker.loop import AgentRunner
from worker.scheduler import RoundRobinScheduler
from worker.telemetry import RunTelemetry
from worker.tools import default_tools

_run_queued_event: asyncio.Event | None = None
_redis_factory: Callable[[], Redis] | None = None


def set_in_process_redis_factory(factory: Callable[[], Redis] | None) -> None:
    """Override Redis client creation for in-process worker tests."""
    global _redis_factory
    _redis_factory = factory


def notify_run_queued() -> None:
    """Wake the in-process worker without polling Redis."""
    if _run_queued_event is not None:
        _run_queued_event.set()


async def apply_demo_ttl(
    redis: Redis, org_id: str, tenant_id: str, run_id: str, ttl_s: int
) -> None:
    """Apply short retention TTL to demo run keys to stay within free-tier RAM."""
    if ttl_s <= 0:
        return
    await redis.expire(keys.run_key(org_id, tenant_id, run_id), ttl_s)
    await redis.expire(keys.run_events_key(org_id, tenant_id, run_id), ttl_s)
    await redis.expire(keys.checkpoint_key(org_id, tenant_id, run_id), ttl_s)


async def _wait_for_work_or_stop(
    work_event: asyncio.Event, stop_event: asyncio.Event, timeout_s: float
) -> None:
    wait_work = asyncio.create_task(work_event.wait())
    wait_stop = asyncio.create_task(stop_event.wait())
    try:
        _, pending = await asyncio.wait(
            {wait_work, wait_stop},
            timeout=timeout_s,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    except asyncio.CancelledError:
        for task in (wait_work, wait_stop):
            task.cancel()
        raise


async def run_in_process_worker(
    stop_event: asyncio.Event, *, fallback_interval_s: float = 60.0
) -> None:
    """Drain queued runs on wakeup; sleep with zero Redis commands while idle."""
    global _run_queued_event
    work_event = asyncio.Event()
    _run_queued_event = work_event

    owns_redis = _redis_factory is None
    redis = (
        _redis_factory()
        if _redis_factory is not None
        else from_url(
            os.getenv("REDIS_URL", "redis://localhost:6379/0"), decode_responses=True
        )
    )
    demo_ttl_s = int(os.getenv("DEMO_RUN_TTL_S", "0") or "0")
    workspace = Path(os.getenv("WORKER_WORKSPACE", "/tmp/agent-workspace"))
    runner = AgentRunner(
        redis,
        llm=get_llm_client(),
        tools=default_tools(workspace),
        telemetry=RunTelemetry.from_env(),
    )
    scheduler = RoundRobinScheduler(redis, runner, worker_id=f"api-{uuid4().hex[:12]}")

    try:
        while not stop_event.is_set():
            work_event.clear()
            while not stop_event.is_set():
                item = await scheduler.run_once()
                if item is None:
                    break
                tenant_id, state = item
                if demo_ttl_s > 0:
                    await apply_demo_ttl(
                        redis, state.org_id, tenant_id, state.run_id, demo_ttl_s
                    )
            if stop_event.is_set() or work_event.is_set():
                continue
            await _wait_for_work_or_stop(work_event, stop_event, fallback_interval_s)
    finally:
        _run_queued_event = None
        if owns_redis:
            await redis.aclose()

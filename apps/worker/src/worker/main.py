import asyncio
import json
import os
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from redis.asyncio import from_url

from worker.llm import get_llm_client
from worker.loop import AgentRunner
from worker.scheduler import RoundRobinScheduler
from worker.telemetry import RunTelemetry
from worker.tools import default_tools


class WorkerSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    redis_url: str = "redis://localhost:6379/0"
    run_id: str = "worker-bootstrap"
    tenant_id: str = "system"
    idle_poll_s: float = 2.0


def log_event(message: str, run_id: str, tenant_id: str) -> None:
    print(
        json.dumps(
            {
                "level": "info",
                "message": message,
                "run_id": run_id,
                "tenant_id": tenant_id,
            }
        ),
        flush=True,
    )


async def run() -> None:
    settings = WorkerSettings(
        redis_url=os.getenv("REDIS_URL", "redis://localhost:6379/0"),
        run_id=os.getenv("RUN_ID", "worker-bootstrap"),
        tenant_id=os.getenv("TENANT_ID", "system"),
        idle_poll_s=float(os.getenv("WORKER_IDLE_POLL_S", "2.0")),
    )
    redis = from_url(settings.redis_url, decode_responses=True)
    workspace = Path(os.getenv("WORKER_WORKSPACE", "/tmp/agent-workspace"))
    runner = AgentRunner(
        redis,
        llm=get_llm_client(),
        tools=default_tools(workspace),
        telemetry=RunTelemetry.from_env(),
    )
    # Leases are renewed and released by worker ID, so no two workers may share one.
    worker_id = f"worker-{uuid4().hex[:12]}"
    scheduler = RoundRobinScheduler(redis, runner, worker_id=worker_id)
    try:
        await redis.ping()
        log_event("worker ready", run_id=settings.run_id, tenant_id=settings.tenant_id)
        while True:
            claimed = await scheduler.run_once()
            if claimed is None:
                await asyncio.sleep(settings.idle_poll_s)
    finally:
        await redis.aclose()


def main() -> None:
    asyncio.run(run())

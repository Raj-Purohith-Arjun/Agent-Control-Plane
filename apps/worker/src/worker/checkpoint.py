"""Fenced per-step checkpoint persistence for crash-resume."""

from typing import cast

from contracts import keys
from contracts._types import ContractModel
from pydantic import Field, NonNegativeInt
from redis.asyncio import Redis

from worker.lease import Lease, StaleFenceError
from worker.llm import ChatMessage

_SAVE_CHECKPOINT_SCRIPT = """
local stored_fence = tonumber(redis.call('GET', KEYS[2]) or '0')
if tonumber(ARGV[1]) < stored_fence then
    return 0
end
redis.call('SET', KEYS[1], ARGV[2])
return 1
"""


class CheckpointData(ContractModel):
    step: NonNegativeInt
    messages: list[ChatMessage] = Field(default_factory=list)
    recent_calls: list[str] = Field(default_factory=list)


class CheckpointStore:
    """Stores and loads fenced step checkpoints in Redis."""

    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def save(self, lease: Lease, checkpoint: CheckpointData) -> None:
        saved = cast(
            int,
            await self.redis.eval(  # type: ignore[misc]
                _SAVE_CHECKPOINT_SCRIPT,
                2,
                keys.checkpoint_key(lease.tenant_id, lease.run_id),
                keys.fence_key(lease.tenant_id, lease.run_id),
                str(lease.fence_token),
                checkpoint.model_dump_json(),
            ),
        )
        if not saved:
            raise StaleFenceError(
                f"stale fence {lease.fence_token} cannot save checkpoint"
            )

    async def load(self, tenant_id: str, run_id: str) -> CheckpointData | None:
        raw = await self.redis.get(keys.checkpoint_key(tenant_id, run_id))
        if raw is None:
            return None
        return CheckpointData.model_validate_json(raw)

"""Fenced per-step checkpoint persistence for crash-resume."""

from datetime import datetime, timedelta
from typing import cast

from contracts import keys
from contracts._types import ContractModel, UtcDatetime, utc_now
from pydantic import Field, NonNegativeFloat, NonNegativeInt
from redis.asyncio import Redis

from worker.lease import Lease, StaleFenceError
from worker.llm import ChatMessage, LLMResponse
from worker.tool_runner import IDEMPOTENCY_TTL_S

_SAVE_CHECKPOINT_SCRIPT = """
local stored_fence = tonumber(redis.call('GET', KEYS[2]) or '0')
if tonumber(ARGV[1]) < stored_fence then
    return 0
end
redis.call('SET', KEYS[1], ARGV[2])
return 1
"""


class PendingStep(ContractModel):
    """The model's answer for a step whose tools may already have started."""

    response: LLMResponse
    saved_at: UtcDatetime = Field(default_factory=utc_now)

    def records_expired(self, now: datetime | None = None) -> bool:
        """Whether Redis may have dropped this step's idempotency records."""
        age = (now or utc_now()) - self.saved_at
        return age >= timedelta(seconds=IDEMPOTENCY_TTL_S)


class CheckpointData(ContractModel):
    step: NonNegativeInt
    messages: list[ChatMessage] = Field(default_factory=list)
    recent_calls: list[str] = Field(default_factory=list)
    tokens_used: NonNegativeInt = 0
    elapsed_s: NonNegativeFloat = 0.0
    pending: PendingStep | None = None


class CheckpointStore:
    """Stores and loads fenced step checkpoints in Redis."""

    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def save(self, lease: Lease, checkpoint: CheckpointData) -> None:
        await self._write(lease, checkpoint)

    async def _write(self, lease: Lease, checkpoint: CheckpointData) -> None:
        saved = cast(
            int,
            await self.redis.eval(  # type: ignore[misc]
                _SAVE_CHECKPOINT_SCRIPT,
                2,
                keys.checkpoint_key(lease.org_id, lease.tenant_id, lease.run_id),
                keys.fence_key(lease.org_id, lease.tenant_id, lease.run_id),
                str(lease.fence_token),
                checkpoint.model_dump_json(exclude_computed_fields=True),
            ),
        )
        if not saved:
            raise StaleFenceError(
                f"stale fence {lease.fence_token} cannot save checkpoint"
            )

    async def save_pending(self, lease: Lease, checkpoint: CheckpointData) -> None:
        """Record the next step's model answer before any of its tools run.

        A worker that takes over acts on this answer instead of asking the model
        again, because a different answer would have different idempotency keys.
        """
        await self._write(lease, checkpoint)

    async def load(
        self, org_id: str, tenant_id: str, run_id: str
    ) -> CheckpointData | None:
        raw = await self.redis.get(keys.checkpoint_key(org_id, tenant_id, run_id))
        if raw is None:
            return None
        return CheckpointData.model_validate_json(raw)

"""Fair per-tenant round-robin scheduler and worker token quota accounting."""

from bisect import bisect_right
from datetime import datetime

from contracts import RunState, keys
from contracts._types import utc_now
from redis.asyncio import Redis

from worker.loop import AgentRunner

_RECORD_TOKENS_SCRIPT = """
local total = redis.call('INCRBY', KEYS[1], tonumber(ARGV[1]))
if total == tonumber(ARGV[1]) then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
end
return total
"""


async def record_token_quota(
    redis: Redis,
    tenant_id: str,
    tokens: int,
    *,
    now: datetime | None = None,
) -> None:
    """Record LLM token usage against the tenant's hourly quota window."""
    if tokens <= 0:
        return
    hour = (now or utc_now()).strftime("%Y%m%d%H")
    quota_key = keys.quota_key(tenant_id, f"tokens_{hour}")
    await redis.eval(  # type: ignore[misc]
        _RECORD_TOKENS_SCRIPT, 1, quota_key, str(tokens), "3660"
    )


class RoundRobinScheduler:
    """Claims queued runs across per-tenant streams in fair round-robin order."""

    def __init__(
        self,
        redis: Redis,
        runner: AgentRunner,
        *,
        worker_id: str = "worker-1",
        lease_ttl_ms: int = 30000,
        default_prompt: str = "Execute run",
    ) -> None:
        self.redis = redis
        self.runner = runner
        self.worker_id = worker_id
        self.lease_ttl_ms = lease_ttl_ms
        self.default_prompt = default_prompt
        self._last_tenant: str | None = None

    async def discover_tenants(self) -> list[str]:
        """Return sorted tenant IDs that currently have non-empty run queues."""
        tenants: set[str] = set()
        pattern = keys.tenant_queue_scan_pattern()
        async for raw_key in self.redis.scan_iter(match=pattern):
            key = str(raw_key)
            parts = key.split(":")
            if len(parts) == 3 and await self.redis.xlen(key) > 0:
                tenants.add(parts[1])
        return sorted(tenants)

    async def claim_next(self) -> tuple[str, str] | None:
        """Claim one queued run_id using rotating round-robin across tenants."""
        tenants = await self.discover_tenants()
        if not tenants:
            return None

        start = (
            0
            if self._last_tenant is None
            else bisect_right(tenants, self._last_tenant) % len(tenants)
        )
        for offset in range(len(tenants)):
            idx = (start + offset) % len(tenants)
            tenant_id = tenants[idx]
            qkey = keys.tenant_queue_key(tenant_id)
            entries = await self.redis.xrange(qkey, min="-", max="+", count=1)
            if not entries:
                continue
            entry_id, fields = entries[0]
            if entry_id is None or not fields or "run_id" not in fields:
                continue
            deleted = await self.redis.xdel(qkey, str(entry_id))
            if deleted:
                self._last_tenant = tenant_id
                return tenant_id, str(fields["run_id"])
        return None

    async def _resolve_prompt(self, tenant_id: str, run_id: str) -> str:
        raw_state = await self.redis.hget(keys.run_key(tenant_id, run_id), "state")  # type: ignore[misc]
        if raw_state is None:
            return self.default_prompt
        persisted = RunState.model_validate_json(raw_state)
        return persisted.prompt if persisted.prompt is not None else self.default_prompt

    async def run_once(self) -> tuple[str, RunState] | None:
        """Claim and execute a single queued run, returning (tenant_id, state)."""
        claimed = await self.claim_next()
        if claimed is None:
            return None
        tenant_id, run_id = claimed
        prompt = await self._resolve_prompt(tenant_id, run_id)
        state = await self.runner.run(
            tenant_id,
            run_id,
            worker_id=self.worker_id,
            prompt=prompt,
            lease_ttl_ms=self.lease_ttl_ms,
        )
        return tenant_id, state

    async def drain(self, *, max_runs: int | None = None) -> list[tuple[str, RunState]]:
        """Drain queued runs in round-robin order until empty or max_runs."""
        results: list[tuple[str, RunState]] = []
        while max_runs is None or len(results) < max_runs:
            item = await self.run_once()
            if item is None:
                break
            results.append(item)
        return results

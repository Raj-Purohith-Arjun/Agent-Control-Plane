"""Bounded, fenced, checkpointed agent execution loop."""

import time
from collections.abc import Callable, Sequence
from typing import Any

from contracts import HaltReason, RunState, RunStatus, Tool
from opentelemetry.trace import Span
from redis.asyncio import Redis

from worker.checkpoint import CheckpointData, CheckpointStore, PendingStep
from worker.events import WorkerEventStore
from worker.lease import Lease, LeaseLostError, LeaseManager, RunAlreadyLeasedError
from worker.lifecycle import RunLifecycle, is_terminal
from worker.llm import ChatMessage, LLMClient, LLMError, LLMResponse, ToolSpec
from worker.telemetry import RunTelemetry
from worker.tool_runner import (
    SideEffectInDoubtError,
    call_llm_with_telemetry,
    canonical_call_signature,
    llm_response_payload,
    log_event,
    record_token_quota,
    run_tool_with_telemetry,
)


class AgentRunner:
    """Executes an agent run with leases, checkpoints, budgets, and loop detection."""

    def __init__(
        self,
        redis: Redis,
        *,
        llm: LLMClient,
        tools: Sequence[Tool[Any, Any]] = (),
        clock: Callable[[], float] = time.monotonic,
        system_prompt: str | None = None,
        max_output_tokens: int = 1024,
        telemetry: RunTelemetry | None = None,
    ) -> None:
        self.redis = redis
        self.llm = llm
        self.tools = {tool.name: tool for tool in tools}
        self.tool_specs = [ToolSpec.from_tool(tool) for tool in tools]
        self.clock = clock
        self.system_prompt = system_prompt
        self.max_output_tokens = max_output_tokens
        self.telemetry = telemetry or RunTelemetry()
        self.leases = LeaseManager(redis)
        self.events = WorkerEventStore(redis)
        self.checkpoints = CheckpointStore(redis)
        self.lifecycle = RunLifecycle(self.leases, self.events)

    def _has_side_effects(self, resp: LLMResponse) -> bool:
        return any(
            call.name in self.tools and self.tools[call.name].side_effecting
            for call in resp.tool_calls
        )

    async def _emit_cancelled(self, state: RunState) -> RunState:
        await self.lifecycle.emit_terminal(state)
        return state

    async def run(
        self,
        tenant_id: str,
        run_id: str,
        *,
        worker_id: str,
        prompt: str,
        lease_ttl_ms: int = 30000,
    ) -> RunState:
        lease = await self.leases.claim_run(
            tenant_id, run_id, worker_id=worker_id, ttl_ms=lease_ttl_ms
        )
        if lease is None:
            raise RunAlreadyLeasedError(f"run {run_id} is already leased")

        started_at = self.clock()
        try:
            with self.telemetry.invoke_agent_span(
                tenant_id=tenant_id, run_id=run_id
            ) as root_span:
                async with self.leases.keep_alive(lease):
                    return await self._run_loop(
                        lease,
                        prompt=prompt,
                        started_at=started_at,
                        root_span=root_span,
                    )
        finally:
            self.telemetry.record_duration(
                self.clock() - started_at, tenant_id=tenant_id
            )
            await self.leases.release_lease(lease)

    async def _run_loop(
        self,
        lease: Lease,
        *,
        prompt: str,
        started_at: float,
        root_span: Span,
    ) -> RunState:
        tenant_id, run_id = lease.tenant_id, lease.run_id
        state = await self.leases.get_run(tenant_id, run_id)
        if state.status is RunStatus.CANCELLED:
            return await self._emit_cancelled(state)
        if is_terminal(state):
            return state

        ids = {"run_id": run_id, "tenant_id": tenant_id}
        checkpoint = await self.checkpoints.load(tenant_id, run_id)
        pending: PendingStep | None = None
        if checkpoint is None:
            messages = [ChatMessage(role="user", content=prompt)]
            recent_calls: list[str] = []
        else:
            messages = list(checkpoint.messages)
            recent_calls = list(checkpoint.recent_calls)
            pending = checkpoint.pending
            started_at -= checkpoint.elapsed_s
            log_event("run.resumed", **ids, step=checkpoint.step)

        if state.status is RunStatus.QUEUED:
            state = await self.leases.write_state_fenced(
                lease,
                expected_version=state.version,
                updater=lambda s: s.model_copy(update={"status": RunStatus.RUNNING}),
            )
            await self.events.append_event(
                tenant_id, run_id, "run.started", {"prompt": prompt}
            )
            log_event("run.started", **ids)
        elif checkpoint is not None and checkpoint.step > state.step:
            # The last worker died after saving this step but before counting it.
            state = await self.lifecycle.advance(
                lease,
                state,
                checkpoint.step,
                max(state.tokens_used, checkpoint.tokens_used),
            )

        # The last worker died after the final answer but before completing the run.
        if pending is None and messages[-1].role == "assistant":
            return await self.lifecycle.succeed(lease, state)

        while True:
            latest = await self.leases.get_run(tenant_id, run_id)
            if latest.status is RunStatus.CANCELLED:
                return await self._emit_cancelled(latest)
            state = latest

            if self.clock() - started_at >= state.config.max_wall_clock_s:
                return await self.lifecycle.halt(
                    lease, state, HaltReason.MAX_WALL_CLOCK, root_span=root_span
                )
            if state.step >= state.config.max_steps:
                return await self.lifecycle.halt(
                    lease, state, HaltReason.MAX_STEPS, root_span=root_span
                )
            if state.tokens_used >= state.config.max_tokens:
                return await self.lifecycle.halt(
                    lease, state, HaltReason.MAX_TOKENS, root_span=root_span
                )

            if not await self.leases.renew_lease(lease):
                raise LeaseLostError(f"lost the lease on run {run_id}")
            step_num = state.step + 1
            if pending is not None:
                resp = pending.response
                if pending.records_expired() and self._has_side_effects(resp):
                    log_event("run.side_effect_records_expired", **ids)
                    return await self.lifecycle.halt(
                        lease, state, HaltReason.ERROR, status=RunStatus.FAILED
                    )
            else:
                await self.events.append_event(
                    tenant_id, run_id, "step.started", {"step": step_num}
                )
                await self.events.append_event(
                    tenant_id, run_id, "llm.request", {"step": step_num}
                )

                try:
                    resp = await call_llm_with_telemetry(
                        self.llm,
                        self.telemetry,
                        tenant_id=tenant_id,
                        run_id=run_id,
                        messages=messages,
                        tool_specs=self.tool_specs,
                        system_prompt=self.system_prompt,
                        max_output_tokens=self.max_output_tokens,
                    )
                except LLMError:
                    return await self.lifecycle.halt(
                        lease,
                        state,
                        HaltReason.ERROR,
                        status=RunStatus.FAILED,
                        root_span=root_span,
                    )

                await self.events.append_event(
                    tenant_id,
                    run_id,
                    "llm.response",
                    llm_response_payload(step_num, resp),
                )
                await record_token_quota(self.redis, tenant_id, resp.usage.total_tokens)
            new_tokens = state.tokens_used + resp.usage.total_tokens
            messages.append(
                ChatMessage(
                    role="assistant", content=resp.text, tool_calls=resp.tool_calls
                )
            )

            if new_tokens >= state.config.max_tokens and (
                resp.tool_calls or new_tokens > state.config.max_tokens
            ):
                return await self.lifecycle.halt(
                    lease,
                    state,
                    HaltReason.MAX_TOKENS,
                    step=step_num,
                    tokens_used=new_tokens,
                    root_span=root_span,
                )

            if resp.tool_calls and pending is None:
                await self.checkpoints.save_pending(
                    lease,
                    CheckpointData(
                        step=state.step,
                        messages=messages[:-1],
                        recent_calls=recent_calls,
                        tokens_used=state.tokens_used,
                        elapsed_s=self.clock() - started_at,
                        pending=PendingStep(response=resp),
                    ),
                )
            pending = None

            for call in resp.tool_calls:
                sig = canonical_call_signature(call)
                recent_calls.append(sig)
                if len(recent_calls) > state.config.loop_window:
                    recent_calls = recent_calls[-state.config.loop_window :]
                if recent_calls.count(sig) >= state.config.loop_repeat_threshold:
                    return await self.lifecycle.halt(
                        lease,
                        state,
                        HaltReason.LOOP_DETECTED,
                        step=step_num,
                        tokens_used=new_tokens,
                        root_span=root_span,
                    )

                try:
                    result = await run_tool_with_telemetry(
                        self.redis,
                        self.tools,
                        self.events,
                        self.telemetry,
                        tenant_id=tenant_id,
                        run_id=run_id,
                        step=step_num,
                        call=call,
                        fence_token=lease.fence_token,
                    )
                except SideEffectInDoubtError:
                    return await self.lifecycle.halt(
                        lease,
                        state,
                        HaltReason.ERROR,
                        status=RunStatus.FAILED,
                        step=step_num,
                        tokens_used=new_tokens,
                        root_span=root_span,
                    )
                messages.append(ChatMessage(role="tool", tool_result=result))

            await self.checkpoints.save(
                lease,
                CheckpointData(
                    step=step_num,
                    messages=messages,
                    recent_calls=recent_calls,
                    tokens_used=new_tokens,
                    elapsed_s=self.clock() - started_at,
                ),
            )
            state = await self.lifecycle.advance(lease, state, step_num, new_tokens)

            if not resp.tool_calls:
                return await self.lifecycle.succeed(lease, state)

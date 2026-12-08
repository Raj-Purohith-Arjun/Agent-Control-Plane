"""Bounded, fenced, checkpointed agent execution loop."""

import time
from collections.abc import Callable, Sequence
from typing import Any

from contracts import EventType, HaltReason, RunState, RunStatus, Tool
from opentelemetry.trace import Span
from redis.asyncio import Redis

from worker.checkpoint import CheckpointData, CheckpointStore
from worker.events import EventStreamClosedError, WorkerEventStore
from worker.lease import Lease, LeaseManager
from worker.llm import ChatMessage, LLMClient, LLMError, ToolSpec
from worker.telemetry import RunTelemetry, mark_span_error
from worker.tool_runner import (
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

    async def _halt(
        self,
        lease: Lease,
        state: RunState,
        reason: HaltReason,
        *,
        status: RunStatus = RunStatus.HALTED,
        step: int | None = None,
        tokens_used: int | None = None,
        root_span: Span | None = None,
    ) -> RunState:
        halted = await self.leases.write_state_fenced(
            lease,
            expected_version=state.version,
            updater=lambda s: s.model_copy(
                update={
                    "status": status,
                    "halt_reason": reason,
                    "step": s.step if step is None else step,
                    "tokens_used": s.tokens_used
                    if tokens_used is None
                    else tokens_used,
                }
            ),
        )
        ev: EventType = "run.failed" if status is RunStatus.FAILED else "run.halted"
        await self.events.append_event(
            lease.tenant_id,
            lease.run_id,
            ev,
            {"halt_reason": reason.value},
        )
        if root_span is not None and status is RunStatus.FAILED:
            mark_span_error(root_span, reason.value)
        log_event(
            ev,
            run_id=lease.run_id,
            tenant_id=lease.tenant_id,
            halt_reason=reason.value,
        )
        return halted

    async def _emit_cancelled(self, state: RunState) -> RunState:
        try:
            payload: dict[str, Any] = {"halt_reason": HaltReason.CANCELLED.value}
            await self.events.append_event(
                state.tenant_id, state.run_id, "run.cancelled", payload
            )
        except EventStreamClosedError:
            pass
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
            raise RuntimeError(f"run {run_id} is already leased")

        started_at = self.clock()
        try:
            with self.telemetry.invoke_agent_span(
                tenant_id=tenant_id, run_id=run_id
            ) as root_span:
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

        checkpoint = await self.checkpoints.load(tenant_id, run_id)
        if checkpoint is None:
            messages = [ChatMessage(role="user", content=prompt)]
            recent_calls: list[str] = []
        else:
            messages = list(checkpoint.messages)
            recent_calls = list(checkpoint.recent_calls)

        if state.status is RunStatus.QUEUED:
            state = await self.leases.write_state_fenced(
                lease,
                expected_version=state.version,
                updater=lambda s: s.model_copy(update={"status": RunStatus.RUNNING}),
            )
            await self.events.append_event(
                tenant_id, run_id, "run.started", {"prompt": prompt}
            )
            log_event("run.started", run_id=run_id, tenant_id=tenant_id)

        while True:
            latest = await self.leases.get_run(tenant_id, run_id)
            if latest.status is RunStatus.CANCELLED:
                return await self._emit_cancelled(latest)
            state = latest

            if self.clock() - started_at >= state.config.max_wall_clock_s:
                return await self._halt(
                    lease, state, HaltReason.MAX_WALL_CLOCK, root_span=root_span
                )
            if state.step >= state.config.max_steps:
                return await self._halt(
                    lease, state, HaltReason.MAX_STEPS, root_span=root_span
                )
            if state.tokens_used >= state.config.max_tokens:
                return await self._halt(
                    lease, state, HaltReason.MAX_TOKENS, root_span=root_span
                )

            await self.leases.renew_lease(lease)
            step_num = state.step + 1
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
                return await self._halt(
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
            new_tokens = state.tokens_used + resp.usage.total_tokens
            await record_token_quota(self.redis, tenant_id, resp.usage.total_tokens)
            messages.append(
                ChatMessage(
                    role="assistant", content=resp.text, tool_calls=resp.tool_calls
                )
            )

            if new_tokens >= state.config.max_tokens and (
                resp.tool_calls or new_tokens > state.config.max_tokens
            ):
                return await self._halt(
                    lease,
                    state,
                    HaltReason.MAX_TOKENS,
                    step=step_num,
                    tokens_used=new_tokens,
                    root_span=root_span,
                )

            for call in resp.tool_calls:
                sig = canonical_call_signature(call)
                recent_calls.append(sig)
                if len(recent_calls) > state.config.loop_window:
                    recent_calls = recent_calls[-state.config.loop_window :]
                if recent_calls.count(sig) >= state.config.loop_repeat_threshold:
                    return await self._halt(
                        lease,
                        state,
                        HaltReason.LOOP_DETECTED,
                        step=step_num,
                        tokens_used=new_tokens,
                        root_span=root_span,
                    )

                result = await run_tool_with_telemetry(
                    self.redis,
                    self.tools,
                    self.events,
                    self.telemetry,
                    tenant_id=tenant_id,
                    run_id=run_id,
                    step=step_num,
                    call=call,
                )
                messages.append(ChatMessage(role="tool", tool_result=result))

            await self.checkpoints.save(
                lease,
                CheckpointData(
                    step=step_num, messages=messages, recent_calls=recent_calls
                ),
            )

            def _advance_step(
                s: RunState, sn: int = step_num, nt: int = new_tokens
            ) -> RunState:
                return s.model_copy(update={"step": sn, "tokens_used": nt})

            state = await self.leases.write_state_fenced(
                lease, expected_version=state.version, updater=_advance_step
            )
            await self.events.append_event(
                tenant_id, run_id, "checkpoint.saved", {"step": step_num}
            )

            if not resp.tool_calls:
                succeeded = await self.leases.write_state_fenced(
                    lease,
                    expected_version=state.version,
                    updater=lambda s: s.model_copy(
                        update={"status": RunStatus.SUCCEEDED, "halt_reason": None}
                    ),
                )
                await self.events.append_event(tenant_id, run_id, "run.completed")
                log_event("run.completed", run_id=run_id, tenant_id=tenant_id)
                return succeeded

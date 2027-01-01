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
from worker.llm import ChatMessage, LLMClient, LLMError
from worker.progress import RunProgress, exhausted_budget
from worker.steps import StepRunner
from worker.telemetry import RunTelemetry
from worker.tool_runner import SideEffectInDoubtError, log_event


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
        self.clock = clock
        self.telemetry = telemetry or RunTelemetry()
        self.leases = LeaseManager(redis)
        self.events = WorkerEventStore(redis)
        self.checkpoints = CheckpointStore(redis)
        self.lifecycle = RunLifecycle(self.leases, self.events)
        self.steps = StepRunner(
            redis,
            llm=llm,
            tools=tools,
            events=self.events,
            telemetry=self.telemetry,
            system_prompt=system_prompt,
            max_output_tokens=max_output_tokens,
        )

    async def _emit_cancelled(self, state: RunState) -> RunState:
        await self.lifecycle.close_log(state)
        return state

    async def run(
        self,
        org_id: str,
        tenant_id: str,
        run_id: str,
        *,
        worker_id: str,
        prompt: str,
        lease_ttl_ms: int = 30000,
    ) -> RunState:
        lease = await self.leases.claim_run(
            org_id, tenant_id, run_id, worker_id=worker_id, ttl_ms=lease_ttl_ms
        )
        if lease is None:
            raise RunAlreadyLeasedError(f"run {run_id} is already leased")

        started_at = self.clock()
        try:
            with self.telemetry.invoke_agent_span(
                org_id=org_id, tenant_id=tenant_id, run_id=run_id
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
                self.clock() - started_at, org_id=org_id, tenant_id=tenant_id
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
        state = await self.leases.get_run(lease.org_id, lease.tenant_id, lease.run_id)
        if state.status is RunStatus.CANCELLED:
            return await self._emit_cancelled(state)
        if is_terminal(state):
            return state

        state, progress = await self._start_or_resume(
            lease, state, prompt=prompt, started_at=started_at
        )
        # The last worker died after the final answer but before completing the run.
        if progress.has_final_answer:
            return await self.lifecycle.succeed(lease, state)

        while True:
            state = await self.leases.get_run(
                lease.org_id, lease.tenant_id, lease.run_id
            )
            if state.status is RunStatus.CANCELLED:
                return await self._emit_cancelled(state)

            exhausted = exhausted_budget(state, self.clock() - progress.started_at)
            if exhausted is not None:
                return await self.lifecycle.halt(
                    lease, state, exhausted, root_span=root_span
                )
            if not await self.leases.renew_lease(lease):
                raise LeaseLostError(f"lost the lease on run {lease.run_id}")

            state = await self._run_step(lease, state, progress, root_span)
            if is_terminal(state):
                return state

    async def _start_or_resume(
        self, lease: Lease, state: RunState, *, prompt: str, started_at: float
    ) -> tuple[RunState, RunProgress]:
        """Mark a queued run as started, or pick up where the last worker stopped."""
        ids = {
            "run_id": lease.run_id,
            "org_id": lease.org_id,
            "tenant_id": lease.tenant_id,
        }
        checkpoint = await self.checkpoints.load(
            lease.org_id, lease.tenant_id, lease.run_id
        )
        if checkpoint is None:
            progress = RunProgress.begin(prompt, started_at)
        else:
            progress = RunProgress.resume(checkpoint, started_at)
            log_event("run.resumed", **ids, step=checkpoint.step)

        if state.status is RunStatus.QUEUED:
            state = await self.leases.write_state_fenced(
                lease,
                expected_version=state.version,
                updater=lambda s: s.model_copy(update={"status": RunStatus.RUNNING}),
            )
            await self.events.append_event(
                lease.org_id,
                lease.tenant_id,
                lease.run_id,
                "run.started",
                {"prompt": prompt},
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
        return state, progress

    async def _run_step(
        self, lease: Lease, state: RunState, progress: RunProgress, root_span: Span
    ) -> RunState:
        """Run one step and return the run's new state, terminal if it ended here."""
        step_num = state.step + 1
        pending, progress.pending = progress.pending, None
        if pending is not None:
            resp = pending.response
            if pending.records_expired() and self.steps.has_side_effects(resp):
                log_event(
                    "run.side_effect_records_expired",
                    run_id=lease.run_id,
                    org_id=lease.org_id,
                    tenant_id=lease.tenant_id,
                )
                return await self.lifecycle.halt(
                    lease, state, HaltReason.ERROR, status=RunStatus.FAILED
                )
        else:
            try:
                resp = await self.steps.ask_model(lease, step_num, progress.messages)
            except LLMError:
                return await self.lifecycle.halt(
                    lease,
                    state,
                    HaltReason.ERROR,
                    status=RunStatus.FAILED,
                    root_span=root_span,
                )

        new_tokens = state.tokens_used + resp.usage.total_tokens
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
                    messages=progress.messages,
                    recent_calls=progress.recent_calls,
                    tokens_used=state.tokens_used,
                    elapsed_s=self.clock() - progress.started_at,
                    pending=PendingStep(response=resp),
                ),
            )
        progress.messages.append(
            ChatMessage(role="assistant", content=resp.text, tool_calls=resp.tool_calls)
        )

        for call in resp.tool_calls:
            if progress.is_looping(call, state.config):
                return await self.lifecycle.halt(
                    lease,
                    state,
                    HaltReason.LOOP_DETECTED,
                    step=step_num,
                    tokens_used=new_tokens,
                    root_span=root_span,
                )
            try:
                result = await self.steps.run_tool(lease, step_num, call)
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
            progress.messages.append(ChatMessage(role="tool", tool_result=result))

        await self.checkpoints.save(
            lease,
            CheckpointData(
                step=step_num,
                messages=progress.messages,
                recent_calls=progress.recent_calls,
                tokens_used=new_tokens,
                elapsed_s=self.clock() - progress.started_at,
            ),
        )
        state = await self.lifecycle.advance(lease, state, step_num, new_tokens)
        if resp.tool_calls:
            return state
        return await self.lifecycle.succeed(lease, state)

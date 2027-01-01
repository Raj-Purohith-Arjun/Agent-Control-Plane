"""State transitions shared by the agent loop and stalled-run recovery."""

from contextlib import suppress
from typing import Any

from contracts import EventType, HaltReason, RunState, RunStatus
from opentelemetry.trace import Span

from worker.events import EventStreamClosedError, WorkerEventStore
from worker.lease import Lease, LeaseManager
from worker.telemetry import mark_span_error
from worker.tool_runner import log_event

_TERMINAL_EVENTS: dict[RunStatus, EventType] = {
    RunStatus.SUCCEEDED: "run.completed",
    RunStatus.FAILED: "run.failed",
    RunStatus.HALTED: "run.halted",
    RunStatus.CANCELLED: "run.cancelled",
}


def is_terminal(state: RunState) -> bool:
    return state.status in _TERMINAL_EVENTS


class RunLifecycle:
    """Writes a run's step and final states, each followed by its event."""

    def __init__(self, leases: LeaseManager, events: WorkerEventStore) -> None:
        self.leases = leases
        self.events = events

    async def emit_terminal(self, state: RunState) -> None:
        payload: dict[str, Any] = (
            {}
            if state.halt_reason is None
            else {"halt_reason": state.halt_reason.value}
        )
        event = _TERMINAL_EVENTS[state.status]
        await self.events.append_event(
            state.org_id, state.tenant_id, state.run_id, event, payload
        )
        log_event(
            event,
            run_id=state.run_id,
            org_id=state.org_id,
            tenant_id=state.tenant_id,
            **payload,
        )

    async def close_log(self, state: RunState) -> None:
        """Add the final event to a finished run, unless its log already has one.

        The process that finished the run may have died before logging it, or may be
        logging it right now. The log takes only one final event, so either can win.
        """
        with suppress(EventStreamClosedError):
            await self.emit_terminal(state)

    async def advance(
        self, lease: Lease, state: RunState, step: int, tokens_used: int
    ) -> RunState:
        advanced = await self.leases.write_state_fenced(
            lease,
            expected_version=state.version,
            updater=lambda s: s.model_copy(
                update={"step": step, "tokens_used": tokens_used}
            ),
        )
        await self.events.append_event(
            lease.org_id,
            lease.tenant_id,
            lease.run_id,
            "checkpoint.saved",
            {"step": step},
        )
        return advanced

    async def succeed(self, lease: Lease, state: RunState) -> RunState:
        succeeded = await self.leases.write_state_fenced(
            lease,
            expected_version=state.version,
            updater=lambda s: s.model_copy(
                update={"status": RunStatus.SUCCEEDED, "halt_reason": None}
            ),
        )
        await self.emit_terminal(succeeded)
        return succeeded

    async def halt(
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
        await self.emit_terminal(halted)
        if root_span is not None and status is RunStatus.FAILED:
            mark_span_error(root_span, reason.value)
        return halted

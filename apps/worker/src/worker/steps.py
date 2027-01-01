"""The two halves of one agent step: asking the model and running its tools."""

from collections.abc import Sequence
from typing import Any

from contracts import Tool, ToolCall, ToolResult
from redis.asyncio import Redis

from worker.events import WorkerEventStore
from worker.lease import Lease
from worker.llm import ChatMessage, LLMClient, LLMResponse, ToolSpec
from worker.telemetry import RunTelemetry
from worker.tool_runner import (
    call_llm_with_telemetry,
    llm_response_payload,
    record_token_quota,
    run_tool_with_telemetry,
)


class StepRunner:
    """Calls the model and the tools for a leased run, and logs each as an event."""

    def __init__(
        self,
        redis: Redis,
        *,
        llm: LLMClient,
        tools: Sequence[Tool[Any, Any]],
        events: WorkerEventStore,
        telemetry: RunTelemetry,
        system_prompt: str | None,
        max_output_tokens: int,
    ) -> None:
        self.redis = redis
        self.llm = llm
        self.tools = {tool.name: tool for tool in tools}
        self.tool_specs = [ToolSpec.from_tool(tool) for tool in tools]
        self.events = events
        self.telemetry = telemetry
        self.system_prompt = system_prompt
        self.max_output_tokens = max_output_tokens

    def has_side_effects(self, resp: LLMResponse) -> bool:
        return any(
            call.name in self.tools and self.tools[call.name].side_effecting
            for call in resp.tool_calls
        )

    async def ask_model(
        self, lease: Lease, step: int, messages: Sequence[ChatMessage]
    ) -> LLMResponse:
        """Get the model's answer for a step. Raises LLMError if the call fails."""
        org_id, tenant_id, run_id = lease.org_id, lease.tenant_id, lease.run_id
        await self.events.append_event(
            org_id, tenant_id, run_id, "step.started", {"step": step}
        )
        await self.events.append_event(
            org_id, tenant_id, run_id, "llm.request", {"step": step}
        )
        resp = await call_llm_with_telemetry(
            self.llm,
            self.telemetry,
            org_id=org_id,
            tenant_id=tenant_id,
            run_id=run_id,
            messages=messages,
            tool_specs=self.tool_specs,
            system_prompt=self.system_prompt,
            max_output_tokens=self.max_output_tokens,
        )
        await self.events.append_event(
            org_id, tenant_id, run_id, "llm.response", llm_response_payload(step, resp)
        )
        await record_token_quota(self.redis, org_id, tenant_id, resp.usage.total_tokens)
        return resp

    async def run_tool(self, lease: Lease, step: int, call: ToolCall) -> ToolResult:
        """Run one tool call. Raises SideEffectInDoubtError if it may have run before."""
        return await run_tool_with_telemetry(
            self.redis,
            self.tools,
            self.events,
            self.telemetry,
            org_id=lease.org_id,
            tenant_id=lease.tenant_id,
            run_id=lease.run_id,
            step=step,
            call=call,
            fence_token=lease.fence_token,
        )

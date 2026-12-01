"""Tool execution, argument validation, idempotency caching, and JSON logging."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from contracts import Tool, ToolCall, ToolResult, keys
from contracts._types import utc_now
from pydantic import JsonValue, ValidationError
from redis.asyncio import Redis

from worker.events import WorkerEventStore
from worker.llm import ChatMessage, LLMClient, LLMError, LLMResponse, ToolSpec
from worker.telemetry import (
    ATTR_INPUT_TOKENS,
    ATTR_OUTPUT_TOKENS,
    ATTR_RESPONSE_MODEL,
    RunTelemetry,
    mark_span_error,
)


def log_event(event: str, *, run_id: str, tenant_id: str, **extra: Any) -> None:
    """Emit a structured JSON log line with run_id and tenant_id."""
    record = {"level": "info", "event": event, "run_id": run_id, "tenant_id": tenant_id}
    record.update(extra)
    print(json.dumps(record), flush=True)


async def record_token_quota(redis: Redis, tenant_id: str, tokens: int) -> None:
    """Increment the tenant's hourly token quota counter when tokens > 0."""
    if tokens <= 0:
        return
    qkey = keys.quota_key(tenant_id, f"tokens_{utc_now().strftime('%Y%m%d%H')}")
    total = await redis.incrby(qkey, tokens)
    if total == tokens:
        await redis.expire(qkey, 3660)


def canonical_call_signature(call: ToolCall) -> str:
    """Return a deterministic string signature for loop detection."""
    args_json = json.dumps(call.arguments, sort_keys=True, separators=(",", ":"))
    return f"{call.name}:{args_json}"


def idempotency_digest(
    run_id: str, step: int, tool_name: str, args: dict[str, JsonValue]
) -> str:
    """Hash (run_id, step, tool_name, canonical_args) into a 64-char sha256 hex."""
    canonical = json.dumps(
        {"run_id": run_id, "step": step, "tool": tool_name, "args": args},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def execute_tool(
    redis: Redis,
    tools: Mapping[str, Tool[Any, Any]],
    *,
    tenant_id: str,
    run_id: str,
    step: int,
    call: ToolCall,
) -> ToolResult:
    """Validate and run a tool, caching successful side-effecting results."""
    tool = tools.get(call.name)
    if tool is None:
        return ToolResult(call_id=call.id, ok=False, error=f"unknown tool: {call.name}")

    idem_redis_key: str | None = None
    if tool.side_effecting:
        digest = idempotency_digest(run_id, step, call.name, call.arguments)
        idem_redis_key = keys.idempotency_key(tenant_id, digest)
        cached = await redis.get(idem_redis_key)
        if cached is not None:
            return ToolResult.model_validate_json(cached).model_copy(
                update={"call_id": call.id}
            )

    try:
        validated_args = tool.InputModel.model_validate(call.arguments)
        output_model = await tool.run(validated_args)
        result = ToolResult(
            call_id=call.id,
            ok=True,
            output=output_model.model_dump(mode="json"),
        )
    except ValidationError as exc:
        result = ToolResult(call_id=call.id, ok=False, error=str(exc))
    except Exception as exc:  # noqa: BLE001
        # str(exc) can be empty (e.g. TimeoutError()), which ToolResult rejects.
        error = str(exc) or type(exc).__name__
        result = ToolResult(call_id=call.id, ok=False, error=error)

    if idem_redis_key is not None and result.ok:
        await redis.set(idem_redis_key, result.model_dump_json(), ex=86400)
    return result


def llm_response_payload(step: int, resp: LLMResponse) -> dict[str, JsonValue]:
    """Build deterministic replay payload for an llm.response event."""
    return {
        "step": step,
        "model": resp.model,
        "text": resp.text,
        "stop_reason": resp.stop_reason.value,
        "tokens": resp.usage.total_tokens,
        "input_tokens": resp.usage.input_tokens,
        "output_tokens": resp.usage.output_tokens,
        "tool_calls": [c.model_dump(mode="json") for c in resp.tool_calls],
    }


async def run_tool_with_telemetry(
    redis: Redis,
    tools: Mapping[str, Tool[Any, Any]],
    events: WorkerEventStore,
    telemetry: RunTelemetry,
    *,
    tenant_id: str,
    run_id: str,
    step: int,
    call: ToolCall,
) -> ToolResult:
    """Emit tool.call, execute with OTel tool span + metrics, and emit result/error."""
    tool = tools.get(call.name)
    side_effecting = bool(tool.side_effecting) if tool is not None else False
    await events.append_event(
        tenant_id,
        run_id,
        "tool.call",
        {
            "call_id": call.id,
            "name": call.name,
            "arguments": dict(call.arguments),
            "side_effecting": side_effecting,
        },
    )
    with telemetry.tool_span(
        tenant_id=tenant_id, run_id=run_id, tool_name=call.name, call_id=call.id
    ) as t_span:
        telemetry.record_tool_call(tenant_id=tenant_id)
        result = await execute_tool(
            redis, tools, tenant_id=tenant_id, run_id=run_id, step=step, call=call
        )
        if not result.ok:
            mark_span_error(t_span, "tool_error", result.error or "")

    await events.append_event(
        tenant_id,
        run_id,
        "tool.result" if result.ok else "tool.error",
        {
            "call_id": call.id,
            "name": call.name,
            "ok": result.ok,
            "side_effecting": side_effecting,
            "output": result.output,
            "error": result.error,
        },
    )
    return result


async def call_llm_with_telemetry(
    llm: LLMClient,
    telemetry: RunTelemetry,
    *,
    tenant_id: str,
    run_id: str,
    messages: Sequence[ChatMessage],
    tool_specs: Sequence[ToolSpec],
    system_prompt: str | None,
    max_output_tokens: int,
) -> LLMResponse:
    """Invoke LLMClient inside a chat span and record inference metrics/tokens."""
    with telemetry.chat_span(tenant_id=tenant_id, run_id=run_id) as span:
        telemetry.record_inference_call(tenant_id=tenant_id)
        try:
            resp = await llm.complete(
                messages,
                tool_specs,
                system=system_prompt,
                max_tokens=max_output_tokens,
            )
        except LLMError as exc:
            mark_span_error(span, type(exc).__name__, str(exc))
            raise
        span.set_attribute(ATTR_RESPONSE_MODEL, resp.model)
        span.set_attribute(ATTR_INPUT_TOKENS, resp.usage.input_tokens)
        span.set_attribute(ATTR_OUTPUT_TOKENS, resp.usage.output_tokens)
        return resp

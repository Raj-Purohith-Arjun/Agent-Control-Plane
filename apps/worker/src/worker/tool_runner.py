"""Tool execution, argument validation, idempotency caching, and JSON logging."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any, cast

from contracts import (
    RunScopedTool,
    Tool,
    ToolCall,
    ToolResult,
    canonical_json,
    keys,
)
from contracts._types import utc_now
from pydantic import JsonValue, ValidationError
from redis.asyncio import Redis

from worker.events import WorkerEventStore
from worker.lease import StaleFenceError
from worker.llm import ChatMessage, LLMClient, LLMError, LLMResponse, ToolSpec
from worker.telemetry import (
    ATTR_INPUT_TOKENS,
    ATTR_OUTPUT_TOKENS,
    ATTR_RESPONSE_MODEL,
    RunTelemetry,
    mark_span_error,
)

IDEMPOTENCY_TTL_S = 86400
_STARTED = "started"

# Marks a side effect as started before it runs. A worker that has been replaced
# cannot start one, and nobody can start the same one twice.
_START_SIDE_EFFECT_SCRIPT = """
local existing = redis.call('GET', KEYS[1])
if existing then
    return existing
end
if ARGV[1] ~= '' then
    local stored_fence = tonumber(redis.call('GET', KEYS[2]) or '0')
    if tonumber(ARGV[1]) < stored_fence then
        return 'stale'
    end
end
redis.call('SET', KEYS[1], ARGV[2], 'EX', tonumber(ARGV[3]))
return ''
"""


class SideEffectInDoubtError(Exception):
    """Raised when a side effect was started but its outcome was never recorded."""


def log_event(
    event: str, *, run_id: str, org_id: str, tenant_id: str, **extra: Any
) -> None:
    """Emit a structured JSON log line with run_id, org_id and tenant_id."""
    record = {
        "level": "info",
        "event": event,
        "run_id": run_id,
        "org_id": org_id,
        "tenant_id": tenant_id,
    }
    record.update(extra)
    print(json.dumps(record), flush=True)


async def record_token_quota(
    redis: Redis, org_id: str, tenant_id: str, tokens: int
) -> None:
    """Increment the tenant's hourly token quota counter when tokens > 0."""
    if tokens <= 0:
        return
    qkey = keys.quota_key(org_id, tenant_id, f"tokens_{utc_now().strftime('%Y%m%d%H')}")
    total = await redis.incrby(qkey, tokens)
    if total == tokens:
        await redis.expire(qkey, 3660)


def canonical_call_signature(call: ToolCall) -> str:
    """Return a deterministic string signature for loop detection."""
    args_json = canonical_json(call.arguments)
    return f"{call.name}:{args_json}"


def idempotency_digest(
    run_id: str, step: int, tool_name: str, args: dict[str, JsonValue]
) -> str:
    """Hash (run_id, step, tool_name, canonical_args) into a 64-char sha256 hex."""
    canonical = canonical_json(
        {"run_id": run_id, "step": step, "tool": tool_name, "args": args}
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def execute_tool(
    redis: Redis,
    tools: Mapping[str, Tool[Any, Any]],
    *,
    org_id: str,
    tenant_id: str,
    run_id: str,
    step: int,
    call: ToolCall,
    fence_token: int | None = None,
) -> ToolResult:
    """Validate and run a tool, running each side effect at most once."""
    tool = tools.get(call.name)
    if tool is None:
        return ToolResult(call_id=call.id, ok=False, error=f"unknown tool: {call.name}")
    if isinstance(tool, RunScopedTool):
        tool = tool.for_run(org_id, tenant_id, run_id)

    try:
        validated_args = tool.InputModel.model_validate(call.arguments)
    except ValidationError as exc:
        return ToolResult(call_id=call.id, ok=False, error=str(exc))

    idem_redis_key: str | None = None
    if tool.side_effecting:
        digest = idempotency_digest(run_id, step, call.name, call.arguments)
        idem_redis_key = keys.idempotency_key(org_id, tenant_id, digest)
        recorded = cast(
            str,
            await redis.eval(  # type: ignore[misc]
                _START_SIDE_EFFECT_SCRIPT,
                2,
                idem_redis_key,
                keys.fence_key(org_id, tenant_id, run_id),
                "" if fence_token is None else str(fence_token),
                _STARTED,
                str(IDEMPOTENCY_TTL_S),
            ),
        )
        if recorded == "stale":
            raise StaleFenceError(f"stale fence {fence_token} cannot run {call.name}")
        if recorded == _STARTED:
            raise SideEffectInDoubtError(
                f"{call.name} was started by a worker that died before recording "
                "the outcome; not running it again"
            )
        if recorded:
            return ToolResult.model_validate_json(recorded).model_copy(
                update={"call_id": call.id}
            )

    try:
        output_model = await tool.run(validated_args)
        result = ToolResult(
            call_id=call.id,
            ok=True,
            output=output_model.model_dump(mode="json"),
        )
    except Exception as exc:  # noqa: BLE001
        # str(exc) can be empty (e.g. TimeoutError()), which ToolResult rejects.
        error = str(exc) or type(exc).__name__
        result = ToolResult(call_id=call.id, ok=False, error=error)

    if idem_redis_key is not None:
        # Failures too: a side effect that raised may still have happened.
        await redis.set(idem_redis_key, result.model_dump_json(), ex=IDEMPOTENCY_TTL_S)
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
    org_id: str,
    tenant_id: str,
    run_id: str,
    step: int,
    call: ToolCall,
    fence_token: int | None = None,
) -> ToolResult:
    """Emit tool.call, execute with OTel tool span + metrics, and emit result/error."""
    tool = tools.get(call.name)
    side_effecting = bool(tool.side_effecting) if tool is not None else False
    await events.append_event(
        org_id,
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
    in_doubt: SideEffectInDoubtError | None = None
    with telemetry.tool_span(
        org_id=org_id,
        tenant_id=tenant_id,
        run_id=run_id,
        tool_name=call.name,
        call_id=call.id,
    ) as t_span:
        telemetry.record_tool_call(org_id=org_id, tenant_id=tenant_id)
        try:
            result = await execute_tool(
                redis,
                tools,
                org_id=org_id,
                tenant_id=tenant_id,
                run_id=run_id,
                step=step,
                call=call,
                fence_token=fence_token,
            )
        except SideEffectInDoubtError as exc:
            in_doubt = exc
            result = ToolResult(call_id=call.id, ok=False, error=str(exc))
        if not result.ok:
            mark_span_error(t_span, "tool_error", result.error or "")

    await events.append_event(
        org_id,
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
    if in_doubt is not None:
        raise in_doubt
    return result


async def call_llm_with_telemetry(
    llm: LLMClient,
    telemetry: RunTelemetry,
    *,
    org_id: str,
    tenant_id: str,
    run_id: str,
    messages: Sequence[ChatMessage],
    tool_specs: Sequence[ToolSpec],
    system_prompt: str | None,
    max_output_tokens: int,
) -> LLMResponse:
    """Invoke LLMClient inside a chat span and record inference metrics/tokens."""
    with telemetry.chat_span(org_id=org_id, tenant_id=tenant_id, run_id=run_id) as span:
        telemetry.record_inference_call(org_id=org_id, tenant_id=tenant_id)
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

"""Tool execution, argument validation, idempotency caching, and JSON logging."""

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from contracts import Tool, ToolCall, ToolResult, keys
from pydantic import JsonValue, ValidationError
from redis.asyncio import Redis


def log_event(event: str, *, run_id: str, tenant_id: str, **extra: Any) -> None:
    """Emit a structured JSON log line with run_id and tenant_id."""
    record = {"level": "info", "event": event, "run_id": run_id, "tenant_id": tenant_id}
    record.update(extra)
    print(json.dumps(record), flush=True)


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
        result = ToolResult(call_id=call.id, ok=False, error=str(exc))

    if idem_redis_key is not None and result.ok:
        await redis.set(idem_redis_key, result.model_dump_json(), ex=86400)
    return result

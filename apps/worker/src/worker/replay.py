"""Deterministic run replay engine with event-log integrity verification."""

import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import fakeredis.aioredis
from contracts import (
    GENESIS_HASH,
    Event,
    EventType,
    HaltReason,
    RunState,
    RunStatus,
    Tool,
    ToolCall,
    compute_event_hash,
    keys,
    validate_event_payload,
)
from contracts._types import ContractModel
from pydantic import BaseModel
from redis.asyncio import Redis

from worker.events import _row_to_event
from worker.llm import (
    ChatMessage,
    LLMClient,
    LLMError,
    LLMResponse,
    StopReason,
    ToolSpec,
    Usage,
)
from worker.loop import AgentRunner
from worker.tools import default_tools


class ReplayIntegrityError(Exception):
    """Raised when the recorded event stream fails integrity or chain checks."""


class ReplayMismatchError(Exception):
    """Raised when replayed execution diverges from the recorded trajectory."""


class ReplayReport(ContractModel):
    matched: bool
    events_replayed: int
    side_effects_skipped: int
    trajectory_digest: str
    status: RunStatus
    halt_reason: HaltReason | None = None


def _canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def verify_stream_integrity(
    tenant_id: str,
    run_id: str,
    rows: Sequence[tuple[Any, Mapping[Any, Any] | None]],
) -> list[Event]:
    """Verify monotonic 1..N sequence and SHA-256 hash chain over stream rows."""
    if not rows:
        raise ReplayIntegrityError("event stream is empty")

    events: list[Event] = []
    expected_prev = GENESIS_HASH
    for expected_seq, (_, fields) in enumerate(rows, start=1):
        if fields is None:
            raise ReplayIntegrityError(f"missing fields at seq {expected_seq}")
        try:
            seq = int(fields["seq"])
            event_type = str(fields["type"])
            raw_payload = str(fields.get("payload", "{}"))
            prev_hash = str(fields["prev_hash"])
            event_hash = str(fields["event_hash"])
            canonical = _canonical_json(json.loads(raw_payload))
        except (KeyError, ValueError, TypeError, RecursionError) as exc:
            raise ReplayIntegrityError(
                f"malformed event at seq {expected_seq}"
            ) from exc

        if seq != expected_seq:
            raise ReplayIntegrityError(
                f"sequence gap: expected {expected_seq}, got {seq}"
            )
        if prev_hash != expected_prev:
            raise ReplayIntegrityError(f"broken prev_hash link at seq {seq}")

        expected_hash = compute_event_hash(seq, event_type, canonical, prev_hash)
        if event_hash != expected_hash:
            raise ReplayIntegrityError(f"hash mismatch at seq {seq}")

        # A consistent hash proves nothing about shape, and ts is not hashed.
        try:
            event = _row_to_event(tenant_id, run_id, fields)
            validate_event_payload(event.type, event.payload)
        except (KeyError, ValueError, RecursionError) as exc:
            raise ReplayIntegrityError(f"malformed event at seq {seq}") from exc
        events.append(event)
        expected_prev = event_hash
    return events


class RecordedLLM(LLMClient):
    """Replays recorded LLMResponse objects from verified llm.response events."""

    def __init__(self, events: Sequence[Event]) -> None:
        self._responses: list[LLMResponse] = []
        for ev in events:
            if ev.type != "llm.response":
                continue
            p = ev.payload
            raw_calls = p.get("tool_calls", [])
            calls = [
                ToolCall.model_validate(c)
                for c in (raw_calls if isinstance(raw_calls, list) else [])
            ]
            self._responses.append(
                LLMResponse(
                    model=str(p.get("model", "recorded")),
                    text=str(p.get("text", "")),
                    tool_calls=calls,
                    stop_reason=StopReason(str(p.get("stop_reason", "end_turn"))),
                    usage=Usage(
                        input_tokens=int(p.get("input_tokens", 0)),  # type: ignore[arg-type]
                        output_tokens=int(p.get("output_tokens", 0)),  # type: ignore[arg-type]
                    ),
                )
            )
        self._idx = 0

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec] = (),
        *,
        system: str | None = None,
        max_tokens: int = 1024,
    ) -> LLMResponse:
        if self._idx >= len(self._responses):
            raise LLMError("recorded llm.response sequence exhausted")
        resp = self._responses[self._idx]
        self._idx += 1
        return resp


class _OpLogTracker:
    """Operation-log lookup for side-effecting tool calls during replay."""

    def __init__(self, events: Sequence[Event]) -> None:
        self.side_effects_skipped = 0
        self._entries: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        calls_by_id: dict[str, tuple[str, dict[str, Any]]] = {}
        for ev in events:
            if ev.type == "tool.call" and ev.payload.get("side_effecting"):
                cid = str(ev.payload.get("call_id", ""))
                name = str(ev.payload.get("name", ""))
                args = ev.payload.get("arguments", {})
                calls_by_id[cid] = (name, dict(args) if isinstance(args, dict) else {})
            elif ev.type in ("tool.result", "tool.error"):
                cid = str(ev.payload.get("call_id", ""))
                if cid in calls_by_id:
                    name, args = calls_by_id.pop(cid)
                    self._entries.append((name, args, dict(ev.payload)))
        self._idx = 0

    def consume(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if self._idx >= len(self._entries):
            raise ReplayMismatchError(f"unexpected side-effecting tool call: {name}")
        rec_name, rec_args, rec_result = self._entries[self._idx]
        if rec_name != name or _canonical_json(rec_args) != _canonical_json(args):
            raise ReplayMismatchError(
                f"side-effecting call mismatch: expected {rec_name}({rec_args}), "
                f"got {name}({args})"
            )
        self._idx += 1
        self.side_effects_skipped += 1
        return rec_result


def _wrap_side_effecting_tool(
    original: Tool[Any, Any], tracker: _OpLogTracker
) -> Tool[Any, Any]:
    class _ReplayToolProxy(Tool[Any, Any]):
        name = original.name
        description = original.description
        InputModel = original.InputModel
        OutputModel = original.OutputModel
        side_effecting = True

        async def run(self, args: BaseModel) -> BaseModel:
            rec = tracker.consume(self.name, args.model_dump(mode="json"))
            if not rec.get("ok", False):
                raise RuntimeError(str(rec.get("error", "recorded tool error")))
            return self.OutputModel.model_validate(rec.get("output"))

    return _ReplayToolProxy()


def _trajectory(events: Sequence[Event]) -> list[tuple[EventType, str]]:
    return [(e.type, _canonical_json(e.payload)) for e in events]


async def replay_run(
    source_redis: Redis,
    tenant_id: str,
    run_id: str,
    *,
    tools: Sequence[Tool[Any, Any]] | None = None,
) -> ReplayReport:
    """Verify a run's event log and deterministically replay it in isolation."""
    raw_state = await source_redis.hget(keys.run_key(tenant_id, run_id), "state")  # type: ignore[misc]
    if raw_state is None:
        raise KeyError(run_id)
    recorded_state = RunState.model_validate_json(raw_state)

    rows = (
        await source_redis.xrange(keys.run_events_key(tenant_id, run_id), "-", "+")
    ) or []
    recorded_events = verify_stream_integrity(tenant_id, run_id, rows)

    started = next((e for e in recorded_events if e.type == "run.started"), None)
    if started is None or "prompt" not in started.payload:
        raise ReplayIntegrityError(
            "run.started event with prompt is required for replay"
        )
    prompt = str(started.payload["prompt"])

    tracker = _OpLogTracker(recorded_events)
    base_tools = (
        list(tools) if tools is not None else default_tools(Path("/tmp/replay-sandbox"))
    )
    replay_tools = [
        _wrap_side_effecting_tool(t, tracker) if t.side_effecting else t
        for t in base_tools
    ]

    isolated = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        queued = RunState(
            run_id=run_id,
            tenant_id=tenant_id,
            status=RunStatus.QUEUED,
            version=0,
            config=recorded_state.config,
            created_at=recorded_state.created_at,
            updated_at=recorded_state.created_at,
        )
        await isolated.hset(  # type: ignore[misc]
            keys.run_key(tenant_id, run_id),
            mapping={"state": queued.model_dump_json(), "version": "0"},
        )
        runner = AgentRunner(
            isolated,
            llm=RecordedLLM(recorded_events),
            tools=replay_tools,
        )
        await runner.events.append_event(tenant_id, run_id, "run.queued")
        replayed_state = await runner.run(
            tenant_id, run_id, worker_id="replay-worker", prompt=prompt
        )
        replayed_events = await runner.events.list_events(tenant_id, run_id)
    finally:
        await isolated.aclose()

    rec_traj = _trajectory(recorded_events)
    rep_traj = _trajectory(replayed_events)
    if rec_traj != rep_traj or (
        replayed_state.status,
        replayed_state.halt_reason,
        replayed_state.step,
        replayed_state.tokens_used,
    ) != (
        recorded_state.status,
        recorded_state.halt_reason,
        recorded_state.step,
        recorded_state.tokens_used,
    ):
        raise ReplayMismatchError("replayed trajectory diverged from recorded log")

    digest = hashlib.sha256(_canonical_json(rec_traj).encode("utf-8")).hexdigest()
    return ReplayReport(
        matched=True,
        events_replayed=len(replayed_events),
        side_effects_skipped=tracker.side_effects_skipped,
        trajectory_digest=digest,
        status=replayed_state.status,
        halt_reason=replayed_state.halt_reason,
    )

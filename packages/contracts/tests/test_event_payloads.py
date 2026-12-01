from typing import Any, get_args

import pytest
from contracts import EventType, validate_event_payload
from contracts.payloads import PAYLOAD_MODELS
from pydantic import ValidationError

_CALL = {"call_id": "c1", "name": "calculator", "side_effecting": False}
_RESULT = _CALL | {"ok": True, "output": {"value": 1}, "error": None}
_ERROR = _CALL | {"ok": False, "output": None, "error": "boom"}

VALID: dict[EventType, dict[str, Any]] = {
    "run.queued": {},
    "run.started": {"prompt": "hi"},
    "step.started": {"step": 1},
    "llm.request": {"step": 1},
    "llm.response": {
        "step": 1,
        "model": "m",
        "text": "",
        "stop_reason": "tool_use",
        "tokens": 2,
        "input_tokens": 1,
        "output_tokens": 1,
        "tool_calls": [{"id": "c1", "name": "calculator", "arguments": {}}],
    },
    "tool.call": _CALL | {"arguments": {}},
    "tool.result": _RESULT,
    "tool.error": _ERROR,
    "checkpoint.saved": {"step": 1},
    "run.halted": {"halt_reason": "max_steps"},
    "run.completed": {},
    "run.failed": {"halt_reason": "error"},
    "run.cancelled": {"halt_reason": "cancelled"},
}


def test_every_event_type_has_a_payload_model() -> None:
    assert set(PAYLOAD_MODELS) == set(get_args(EventType)) == set(VALID)


@pytest.mark.parametrize("event_type", list(VALID))
def test_emitted_shapes_validate_and_extra_fields_do_not(event_type: EventType) -> None:
    validate_event_payload(event_type, VALID[event_type])
    with pytest.raises(ValidationError):
        validate_event_payload(event_type, VALID[event_type] | {"extra": 1})


@pytest.mark.parametrize(
    ("event_type", "payload"),
    [
        ("run.started", {}),
        ("step.started", {"step": "1"}),
        ("tool.call", _CALL | {"arguments": {}, "side_effecting": "false"}),
        ("tool.result", _RESULT | {"ok": False}),
        ("tool.result", _RESULT | {"ok": 1}),
        ("tool.error", _ERROR | {"ok": True}),
        ("tool.error", _ERROR | {"ok": 0}),
        ("tool.error", _ERROR | {"error": ""}),
        ("run.halted", {"halt_reason": "bogus"}),
        ("run.cancelled", {}),
        ("run.cancelled", {"halt_reason": "error"}),
    ],
)
def test_invalid_shapes_are_rejected(
    event_type: EventType, payload: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        validate_event_payload(event_type, payload)

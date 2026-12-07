"""Named scripts for ScriptedLLM, selected with LLM_SCRIPT.

Each script is a zero-argument function returning a fresh list of responses,
so clients never share (and mutate) the same queue.
"""

from collections.abc import Callable

from contracts import ToolCall

from worker.llm.errors import LLMConfigError
from worker.llm.models import LLMResponse, StopReason, Usage

ScriptFactory = Callable[[], list[LLMResponse]]

DEFAULT_SCRIPT = "answer_directly"
SCRIPTED_MODEL = "scripted"

_REGISTRY: dict[str, ScriptFactory] = {}


def register_script(name: str) -> Callable[[ScriptFactory], ScriptFactory]:
    def decorator(factory: ScriptFactory) -> ScriptFactory:
        if name in _REGISTRY:
            raise ValueError(f"script {name!r} is already registered")
        _REGISTRY[name] = factory
        return factory

    return decorator


def script_names() -> tuple[str, ...]:
    return tuple(sorted(_REGISTRY))


def get_script(name: str) -> list[LLMResponse]:
    factory = _REGISTRY.get(name)
    if factory is None:
        raise LLMConfigError(
            f"LLM_SCRIPT must be one of {', '.join(script_names())} (got {name!r})"
        )
    return factory()


@register_script("answer_directly")
def answer_directly() -> list[LLMResponse]:
    return [
        LLMResponse(
            text="Hello from the scripted model.",
            stop_reason=StopReason.END_TURN,
            usage=Usage(input_tokens=10, output_tokens=7),
            model=SCRIPTED_MODEL,
        )
    ]


@register_script("tool_use_demo")
def tool_use_demo() -> list[LLMResponse]:
    return [
        LLMResponse(
            tool_calls=[
                ToolCall(
                    id="c1",
                    name="calculator",
                    arguments={"expression": "6 * 7"},
                ),
                ToolCall(
                    id="c2",
                    name="calculator",
                    arguments={"expression": "1 / 0"},
                ),
            ],
            stop_reason=StopReason.TOOL_USE,
            usage=Usage(input_tokens=15, output_tokens=8),
            model=SCRIPTED_MODEL,
        ),
        LLMResponse(
            tool_calls=[
                ToolCall(
                    id="c3",
                    name="write_file",
                    arguments={
                        "path": "answer.txt",
                        "content": "The answer is 42.0",
                    },
                )
            ],
            stop_reason=StopReason.TOOL_USE,
            usage=Usage(input_tokens=20, output_tokens=6),
            model=SCRIPTED_MODEL,
        ),
        LLMResponse(
            text="Computed 42.0 and saved answer.txt.",
            stop_reason=StopReason.END_TURN,
            usage=Usage(input_tokens=22, output_tokens=9),
            model=SCRIPTED_MODEL,
        ),
    ]

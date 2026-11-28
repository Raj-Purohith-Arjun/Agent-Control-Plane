"""Named scripts for ScriptedLLM, selected with LLM_SCRIPT.

Each script is a zero-argument function returning a fresh list of responses,
so clients never share (and mutate) the same queue.
"""

from collections.abc import Callable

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

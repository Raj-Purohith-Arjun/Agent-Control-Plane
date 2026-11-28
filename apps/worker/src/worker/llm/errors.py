class LLMError(Exception):
    """Base class for LLM client errors."""


class LLMConfigError(LLMError):
    """The LLM client cannot be built from the given configuration."""


class MissingAPIKeyError(LLMConfigError):
    """The selected provider needs an API key that is not set."""


class LLMResponseError(LLMError):
    """The provider returned something we cannot normalize."""


class ScriptExhaustedError(LLMError):
    """ScriptedLLM was called more times than it has responses."""

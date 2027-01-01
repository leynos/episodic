"""Configuration and runtime values for the OpenAI-compatible LLM adapter."""

import dataclasses as dc
import typing as typ

from episodic.llm.openai_api.utils_config import (
    _DEFAULT_CHARS_PER_TOKEN,
    _validate_llm_config,
)
from episodic.llm.ports import LLMProviderOperation
from episodic.request_correlation import DEFAULT_CORRELATION_HEADER_NAME

if typ.TYPE_CHECKING:
    import httpx


@dc.dataclass(frozen=True, slots=True)
class OpenAICompatibleLLMConfig:
    """Configuration for the OpenAI-compatible HTTP adapter.

    Parameters
    ----------
    base_url
        Base provider URL, without an operation path. The adapter strips a
        trailing slash before appending OpenAI-compatible endpoint paths.
    api_key
        Bearer token used for provider HTTP requests.
    provider_operation
        Default operation shape to use when a request does not set
        ``provider_operation``. Accepts ``LLMProviderOperation`` values or their
        string values.
    max_attempts
        Maximum number of attempts for transient HTTP and transport failures.
    retry_delay_seconds
        Exponential backoff multiplier, in seconds, used between retry
        attempts.
    timeout_seconds
        Total timeout for one provider attempt, in seconds. It also bounds
        HTTPX's per-operation timeout.
    chars_per_token
        Positive finite character-per-token divisor used for preflight prompt
        budget estimation. For example, ``4.0`` estimates one token per four
        prompt characters.
    correlation_header_name
        Outbound header used to propagate the active request correlation
        identifier. Defaults to ``X-Correlation-ID``.
    transport
        Optional ``httpx.AsyncBaseTransport`` used by the adapter-owned client,
        such as ``httpx.MockTransport`` in tests. Ignored for injected clients.

    Raises
    ------
    ValueError
        Raised by ``_validate_llm_config`` when any configuration value is
        missing, has the wrong type, or violates the supported numeric bounds.
    """

    base_url: str
    api_key: str
    provider_operation: LLMProviderOperation | str = (
        LLMProviderOperation.CHAT_COMPLETIONS
    )
    max_attempts: int = 3
    retry_delay_seconds: float = 0.5
    timeout_seconds: float = 30.0
    chars_per_token: float = _DEFAULT_CHARS_PER_TOKEN
    # Optional provider-specific request options; see OpenAIPayloadOptions.
    reasoning_effort: str | None = None
    service_tier: str | None = None
    token_limit_param: str = "max_tokens"  # ruff: ignore[hardcoded-password-string] - parameter name, not a secret.
    correlation_header_name: str = DEFAULT_CORRELATION_HEADER_NAME
    transport: httpx.AsyncBaseTransport | None = None

    __post_init__ = _validate_llm_config

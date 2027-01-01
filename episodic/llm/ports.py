"""Port contracts for Large Language Model (LLM) interactions.

This module defines provider-agnostic data transfer objects and the outbound
LLM protocol used by orchestration code.
"""

import dataclasses as dc
import enum
import typing as typ

from episodic.cost._time import require_aware

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt

    from episodic.canonical.execution_deadline import ExecutionDeadline
    from episodic.cost.ports import UsageSource


class LLMProviderOperation(enum.StrEnum):
    """Supported OpenAI-compatible provider operation shapes."""

    CHAT_COMPLETIONS = "chat_completions"
    RESPONSES = "responses"


@dc.dataclass(frozen=True, slots=True)
class LLMTokenBudget:
    """Token budget constraints enforced around one LLM request."""

    max_input_tokens: int
    max_output_tokens: int
    max_total_tokens: int | None = None

    def __post_init__(self) -> None:
        """Reject negative token budgets at construction time."""
        if self.max_input_tokens < 0:
            msg = "max_input_tokens must be non-negative."
            raise ValueError(msg)
        if self.max_output_tokens < 0:
            msg = "max_output_tokens must be non-negative."
            raise ValueError(msg)
        if self.max_total_tokens is not None and self.max_total_tokens < 0:
            msg = "max_total_tokens must be non-negative."
            raise ValueError(msg)


@dc.dataclass(frozen=True, slots=True)
class LLMUsage:
    """Normalized token usage metadata returned by LLM providers.

    Attributes
    ----------
    input_tokens : int
        Number of prompt/input tokens consumed.
    output_tokens : int
        Number of completion/output tokens consumed.
    total_tokens : int
        Total billable tokens for the request.
    """

    input_tokens: int
    output_tokens: int
    total_tokens: int


@dc.dataclass(frozen=True, slots=True)
class ProviderCallUsage:
    """Provider-specific usage envelope for cost accounting.

    Attributes
    ----------
    usage_metrics : Mapping[str, int]
        Provider usage by canonical metric.
    usage_source : UsageSource
        How the metric values were obtained.
    usage_complete : bool
        Whether all expected metrics were available.
    provider_response_id : str
        Opaque response identifier supplied by the provider.
    finish_reason : str | None
        Provider completion reason, if supplied.
    started_at : dt.datetime | None
        Timezone-aware call start, if captured by the adapter.
    latency_ms : int
        Call latency in milliseconds.
    """

    usage_metrics: cabc.Mapping[str, int]
    usage_source: UsageSource
    usage_complete: bool
    provider_response_id: str
    finish_reason: str | None
    started_at: dt.datetime | None
    latency_ms: int

    def __post_init__(self) -> None:
        """Validate the call start when one is available."""
        if self.started_at is not None:
            require_aware(self.started_at, field="started_at")


@dc.dataclass(frozen=True, slots=True)
class LLMResponse:
    """Normalized LLM response payload.

    Attributes
    ----------
    text : str
        Generated text output.
    model : str
        Provider model identifier used for generation.
    provider_response_id : str
        Provider-native response identifier.
    finish_reason : str | None
        Completion stop reason when provided by the vendor.
    usage : LLMUsage
        Normalized usage metadata used for accounting.
    provider_call_usage : ProviderCallUsage | None
        Provider-specific usage metrics for cost ledger pricing.
    """

    text: str
    model: str
    provider_response_id: str
    finish_reason: str | None
    usage: LLMUsage
    provider_call_usage: ProviderCallUsage | None = None


@dc.dataclass(frozen=True, slots=True)
class LLMRequest:
    """Provider-neutral request payload for outbound LLM generation."""

    model: str
    prompt: str
    system_prompt: str | None = None
    provider_operation: LLMProviderOperation | str | None = None
    token_budget: LLMTokenBudget | None = None
    # Request a JSON object without surrounding prose or markdown fences.
    # This does not define or validate a schema; callers validate the result's
    # shape separately. Adapters must honor the request or fail if unsupported.
    json_response: bool = False
    # When present, no provider attempt may begin unless its whole timeout
    # fits before this execution deadline.
    deadline: ExecutionDeadline | None = None


class LLMError(Exception):
    """Base exception for LLM port failures."""


class LLMTokenBudgetExceededError(LLMError):
    """Raised when an LLM request exceeds its configured token budget."""


class LLMProviderResponseError(LLMError):
    """Raised when a provider returns a non-retryable error response."""


class LLMTransientProviderError(LLMError):
    """Raised when a provider fails transiently after retries are exhausted."""


class LLMDeadlineExceededError(LLMError):
    """Raised when a provider attempt cannot finish before the run deadline."""


@typ.runtime_checkable
class LLMPort(typ.Protocol):
    """Protocol for outbound LLM adapter implementations."""

    async def generate(self, request: LLMRequest) -> LLMResponse:
        """Generate text for a prompt and return usage metadata.

        Parameters
        ----------
        request : LLMRequest
            Provider-neutral generation request, including prompt content,
            optional system guardrails, selected provider operation, and token
            budget metadata.

        Returns
        -------
        LLMResponse
            Normalized provider response and usage details.
        """
        raise NotImplementedError

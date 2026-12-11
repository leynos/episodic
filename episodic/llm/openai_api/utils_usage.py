"""OpenAI-compatible adapter provider usage-budget helpers.

This module validates provider-reported usage counts against the
configured token budget, and requires concrete input/output usage counts on
provider responses so budget enforcement has values to check. Rejections
emit a structured `openai_adapter.usage_budget_exceeded` error event.
"""

import typing as typ

from episodic.llm.openai_api.utils_config import _DEFAULT_CHARS_PER_TOKEN
from episodic.llm.openai_api.utils_logging import _log_error_event, _operation_label
from episodic.llm.ports import (
    LLMProviderOperation,
    LLMProviderResponseError,
    LLMResponse,
    LLMTokenBudget,
    LLMTokenBudgetExceededError,
)

if typ.TYPE_CHECKING:
    from episodic.observability import MetricsPort


# Preserve the existing validation arguments and accept telemetry context by keyword.
# pylint: disable-next=too-many-arguments
def _validate_usage_budget(  # ruff: ignore[too-many-arguments]
    response: LLMResponse,
    token_budget: LLMTokenBudget,
    operation: LLMProviderOperation,
    *,
    chars_per_token: float = _DEFAULT_CHARS_PER_TOKEN,
    metrics: MetricsPort | None = None,
) -> None:
    """Log and count the first provider-reported usage limit exceeded."""
    usage = response.usage
    for reason, actual, limit in (
        ("input", usage.input_tokens, token_budget.max_input_tokens),
        ("output", usage.output_tokens, token_budget.max_output_tokens),
        ("total", usage.total_tokens, token_budget.max_total_tokens),
    ):
        if limit is None or actual <= limit:
            continue

        event = "openai_adapter.usage_budget_exceeded"
        _log_error_event(
            event,
            reason=reason,
            model=response.model,
            provider_operation=_operation_label(operation),
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            total_tokens=usage.total_tokens,
            max_input_tokens=token_budget.max_input_tokens,
            max_output_tokens=token_budget.max_output_tokens,
            max_total_tokens=token_budget.max_total_tokens,
            chars_per_token=chars_per_token,
        )
        if metrics is not None:
            metrics.increment_counter(event, labels={"reason": reason})
        msg = f"Provider usage exceeded {reason} token budget: {actual} > {limit}."
        raise LLMTokenBudgetExceededError(msg)


def _has_non_negative_int_mapping_value(
    payload: dict[str, object],
    field_name: str,
) -> bool:
    """Check whether a mapping field contains a non-negative integer."""
    value = payload.get(field_name)
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _require_concrete_usage_counts(
    payload: dict[str, object],
    operation: LLMProviderOperation,
) -> None:
    """Require concrete input/output usage counts for budget enforcement."""
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        msg = "Provider response omitted concrete usage counts required for budgets."
        raise LLMProviderResponseError(msg)
    usage_mapping = typ.cast("dict[str, object]", usage)

    required_fields = (
        ("prompt_tokens", "completion_tokens")
        if operation is LLMProviderOperation.CHAT_COMPLETIONS
        else ("input_tokens", "output_tokens")
    )
    if not all(
        _has_non_negative_int_mapping_value(usage_mapping, field)
        for field in required_fields
    ):
        msg = "Provider response usage must include concrete input/output token counts."
        raise LLMProviderResponseError(msg)

"""OpenAI-compatible adapter preflight token-budget helpers.

This module estimates prompt tokens from a configured characters-per-token
ratio and rejects requests, before they are sent, whose estimated input or
projected total tokens would exceed the configured token budget. Rejections
emit a structured `openai_adapter.preflight_budget_exceeded` error event.
"""

import math
import typing as typ

from episodic.llm.openai_api.utils_logging import _log_error_event, _operation_label
from episodic.llm.ports import LLMRequest, LLMTokenBudget, LLMTokenBudgetExceededError

if typ.TYPE_CHECKING:
    from episodic.observability import MetricsPort


def _estimate_token_count(chars_per_token: float, *parts: str | None) -> int:
    """Estimate prompt tokens using a configurable characters-per-token ratio."""
    combined = "".join(part for part in parts if part is not None)
    if not combined:
        return 0
    token_count = math.ceil(len(combined) / chars_per_token)
    return token_count - int((token_count - 1) * chars_per_token >= len(combined))


def _validate_preflight_budget(
    request: LLMRequest,
    token_budget: LLMTokenBudget,
    chars_per_token: float,
    *,
    metrics: MetricsPort | None = None,
) -> None:
    """Log and count the first estimated input or projected total overrun."""
    estimated_input = _estimate_token_count(
        chars_per_token, request.system_prompt, request.prompt
    )
    projected_total = estimated_input + token_budget.max_output_tokens
    for reason, estimate, limit in (
        ("input", estimated_input, token_budget.max_input_tokens),
        ("total", projected_total, token_budget.max_total_tokens),
    ):
        if limit is None or estimate <= limit:
            continue

        token_fields = {"estimated_input_tokens": estimated_input}
        if reason == "total":
            token_fields["projected_total_tokens"] = projected_total
        event = "openai_adapter.preflight_budget_exceeded"
        _log_error_event(
            event,
            reason=reason,
            model=request.model,
            provider_operation=_operation_label(request.provider_operation),
            max_input_tokens=token_budget.max_input_tokens,
            max_output_tokens=token_budget.max_output_tokens,
            max_total_tokens=token_budget.max_total_tokens,
            chars_per_token=chars_per_token,
            **token_fields,
        )
        if metrics is not None:
            metrics.increment_counter(event, labels={"reason": reason})
        msg = f"Estimated {reason} token budget exceeded: {estimate} > {limit}."
        raise LLMTokenBudgetExceededError(msg)

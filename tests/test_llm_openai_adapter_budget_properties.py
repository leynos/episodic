"""Property tests for which token limit a budget rejection reports."""

import hypothesis.strategies as st
import pytest
from hypothesis import given, settings

from episodic.llm import LLMRequest, LLMTokenBudget, LLMTokenBudgetExceededError
from episodic.llm.openai_api.utils_config import _BudgetEnforcement
from episodic.llm.openai_api.utils_preflight import _validate_preflight_budget
from episodic.llm.openai_api.utils_usage import _validate_usage_budget
from episodic.llm.ports import LLMProviderOperation, LLMResponse, LLMUsage
from tests.llm_observability_support import RecordingMetrics

# A narrow range makes equality with a limit and multiple overruns common.
_COUNTS = st.integers(min_value=0, max_value=50)
_BUDGETS = st.builds(
    LLMTokenBudget,
    max_input_tokens=_COUNTS,
    max_output_tokens=_COUNTS,
    max_total_tokens=st.none() | _COUNTS,
)


def _first_over(*checks: tuple[str, int, int | None]) -> str | None:
    """Name the first (reason, value, limit) triple whose value is over its limit."""
    return next(
        (
            reason
            for reason, value, limit in checks
            if limit is not None and value > limit
        ),
        None,
    )


@pytest.mark.hypothesis
@given(budget=_BUDGETS, estimated_input=_COUNTS)
@settings(max_examples=200)
def test_preflight_reports_the_first_exceeded_limit(
    budget: LLMTokenBudget,
    estimated_input: int,
) -> None:
    """Preflight checks the input limit, then the projected total."""
    expected = _first_over(
        ("input", estimated_input, budget.max_input_tokens),
        ("total", estimated_input + budget.max_output_tokens, budget.max_total_tokens),
    )
    metrics = RecordingMetrics()
    # One character per token makes the estimate equal the prompt length.
    request = LLMRequest(model="gpt-4o-mini", prompt="x" * estimated_input)
    enforcement = _BudgetEnforcement(chars_per_token=1.0, metrics=metrics)

    if expected is None:
        _validate_preflight_budget(request, budget, enforcement)
        assert not metrics.counters, metrics.counters
        return
    with pytest.raises(LLMTokenBudgetExceededError, match=f"{expected} token budget"):
        _validate_preflight_budget(request, budget, enforcement)
    assert metrics.counters == [
        ("openai_adapter.preflight_budget_exceeded", {"reason": expected})
    ], metrics.counters


@pytest.mark.hypothesis
@given(
    budget=_BUDGETS,
    input_tokens=_COUNTS,
    output_tokens=_COUNTS,
    total_tokens=st.integers(min_value=0, max_value=100),
)
@settings(max_examples=200)
def test_usage_reports_the_first_exceeded_limit(
    budget: LLMTokenBudget,
    input_tokens: int,
    output_tokens: int,
    total_tokens: int,
) -> None:
    """Usage checks the input limit, then output, then total."""
    expected = _first_over(
        ("input", input_tokens, budget.max_input_tokens),
        ("output", output_tokens, budget.max_output_tokens),
        ("total", total_tokens, budget.max_total_tokens),
    )
    metrics = RecordingMetrics()
    response = LLMResponse(
        text="Draft.",
        model="gpt-4o-mini",
        provider_response_id="chatcmpl-property",
        finish_reason="stop",
        usage=LLMUsage(input_tokens, output_tokens, total_tokens),
    )
    operation = LLMProviderOperation.CHAT_COMPLETIONS
    enforcement = _BudgetEnforcement(metrics=metrics)

    if expected is None:
        _validate_usage_budget(response, budget, operation, enforcement)
        assert not metrics.counters, metrics.counters
        return
    with pytest.raises(LLMTokenBudgetExceededError, match=f"{expected} token budget"):
        _validate_usage_budget(response, budget, operation, enforcement)
    assert metrics.counters == [
        ("openai_adapter.usage_budget_exceeded", {"reason": expected})
    ], metrics.counters

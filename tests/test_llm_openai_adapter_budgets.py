"""Unit tests for OpenAI adapter token budget enforcement.

These tests exercise the adapter boundary where provider-neutral `LLMRequest`
budgets become OpenAI-compatible calls. They cover preflight estimates,
post-response provider usage checks, and the shared fixtures that simulate
provider transports without leaving the unit-test layer.
"""

import json
import typing as typ

import httpx
import hypothesis.strategies as st
import pytest
from hypothesis import given, settings

from episodic.llm import (
    LLMProviderResponseError,
    LLMRequest,
    LLMTokenBudget,
    LLMTokenBudgetExceededError,
)
from episodic.llm.openai_adapter import _estimate_token_count
from tests.llm_observability_support import RecordingMetrics

if typ.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion

    from openai_test_types import (
        _OpenAIAdapterFactory,
        _OpenAIJsonResponseBuilder,
        _OpenAILogSpy,
    )

_OVER_BUDGET_USAGE_PAYLOAD: dict[str, object] = {
    "id": "chatcmpl-789",
    "model": "gpt-4o-mini",
    "choices": [{"message": {"content": "Too expensive."}}],
    "usage": {
        "prompt_tokens": 200,
        "completion_tokens": 100,
        "total_tokens": 300,
    },
}

_OVER_BUDGET_USAGE_REQUEST = LLMRequest(
    model="gpt-4o-mini",
    prompt="Draft the episode opener.",
    system_prompt="Keep the output factual and concise.",
    token_budget=LLMTokenBudget(
        max_input_tokens=400,
        max_output_tokens=200,
        max_total_tokens=250,
    ),
)

_PREFLIGHT_OVERFLOW_REQUEST = LLMRequest(
    model="gpt-4o-mini",
    prompt="x" * 10_000,
    system_prompt="system",
    token_budget=LLMTokenBudget(
        max_input_tokens=20,
        max_output_tokens=10,
        max_total_tokens=40,
    ),
)


@given(
    text=st.text(max_size=500),
    chars_per_token=st.floats(
        min_value=0.001,
        max_value=1_000.0,
        allow_nan=False,
        allow_infinity=False,
    ),
)
@settings(max_examples=100)
def test_estimate_token_count_matches_ceiling_ratio(
    text: str,
    chars_per_token: float,
) -> None:
    """Token estimates should preserve the configured finite positive ratio."""
    estimated_tokens = _estimate_token_count(chars_per_token, text)

    assert estimated_tokens >= 0, "estimated_tokens must be non-negative"
    if not text:
        assert estimated_tokens == 0, "empty text must estimate zero tokens"
    else:
        assert (estimated_tokens - 1) * chars_per_token < len(text), (
            "the lower ceiling-ratio bound must not cover the full text"
        )
        assert estimated_tokens * chars_per_token >= len(text), (
            "the upper ceiling-ratio bound must cover the full text"
        )


def test_estimate_token_count_handles_smallest_accepted_ratio() -> None:
    """Estimate with the smallest accepted finite ratio without iteration."""
    estimated_tokens = _estimate_token_count(0.001, "x")

    assert estimated_tokens == 1_000, (
        "the smallest accepted ratio must produce a bounded token estimate"
    )


def _build_budget_request(*, operation: str = "chat_completions") -> LLMRequest:
    """Build a representative budgeted LLMRequest for budget tests."""
    return LLMRequest(
        model="gpt-4o-mini",
        prompt="Draft the episode opener.",
        system_prompt="Keep the output factual and concise.",
        provider_operation=operation,
        token_budget=LLMTokenBudget(
            max_input_tokens=400,
            max_output_tokens=200,
            max_total_tokens=500,
        ),
    )


@pytest.fixture
def usage_budget_transport(
    request: pytest.FixtureRequest,
    openai_json_response: _OpenAIJsonResponseBuilder,
) -> httpx.MockTransport:
    """Build a mock transport for parametrized usage-budget payloads."""
    response_payload = typ.cast("dict[str, object]", request.param)
    return httpx.MockTransport(lambda _r: openai_json_response(response_payload))


@pytest.mark.asyncio
async def test_generate_rejects_prompt_that_exceeds_input_budget(
    openai_adapter_factory: _OpenAIAdapterFactory,
    openai_json_response: _OpenAIJsonResponseBuilder,
) -> None:
    """Reject clearly impossible requests before calling the provider."""
    transport = httpx.MockTransport(lambda _r: openai_json_response({}))
    async with openai_adapter_factory(transport=transport) as adapter:
        with pytest.raises(LLMTokenBudgetExceededError, match="input token budget"):
            await adapter.generate(_PREFLIGHT_OVERFLOW_REQUEST)


@pytest.mark.asyncio
async def test_generate_uses_configured_chars_per_token_for_preflight_budget(
    openai_adapter_factory: _OpenAIAdapterFactory,
    openai_json_response: _OpenAIJsonResponseBuilder,
) -> None:
    """Allow operators to tighten prompt preflight estimation per adapter."""
    transport = httpx.MockTransport(lambda _r: openai_json_response({}))
    async with openai_adapter_factory(
        transport=transport,
        chars_per_token=2.0,
    ) as adapter:
        with pytest.raises(LLMTokenBudgetExceededError, match="input token budget"):
            await adapter.generate(
                LLMRequest(
                    model="gpt-4o-mini",
                    prompt="x" * 41,
                    system_prompt=None,
                    token_budget=LLMTokenBudget(
                        max_input_tokens=20,
                        max_output_tokens=10,
                        max_total_tokens=40,
                    ),
                )
            )


@pytest.mark.asyncio
async def test_generate_preflight_budget_rejection_log_snapshot(
    openai_adapter_factory: _OpenAIAdapterFactory,
    openai_json_response: _OpenAIJsonResponseBuilder,
    openai_log_spy: _OpenAILogSpy,
    snapshot: SnapshotAssertion,
) -> None:
    """Preflight budget failures should emit stable structured diagnostics."""
    metrics = RecordingMetrics()
    transport = httpx.MockTransport(lambda _r: openai_json_response({}))
    async with openai_adapter_factory(transport=transport, metrics=metrics) as adapter:
        with pytest.raises(LLMTokenBudgetExceededError, match="input token budget"):
            await adapter.generate(_PREFLIGHT_OVERFLOW_REQUEST)

    assert metrics.counters == [
        ("openai_adapter.preflight_budget_exceeded", {"reason": "input"})
    ], metrics.counters
    assert not metrics.latencies, "preflight rejection must occur before HTTP"
    assert openai_log_spy.messages == snapshot, (
        "each preflight rejection log payload must match its recorded snapshot"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "usage_budget_transport",
    [
        pytest.param(_OVER_BUDGET_USAGE_PAYLOAD, id="canonical-usage"),
        pytest.param(
            {
                "id": "chatcmpl-790",
                "model": "gpt-4o-mini",
                "choices": [{"message": {"content": "Still too expensive."}}],
                "usage": {
                    "prompt_tokens": 180,
                    "completion_tokens": 120,
                    "total_tokens": 300,
                },
            },
            id="alternate-usage",
        ),
    ],
    indirect=True,
)
async def test_generate_rejects_response_usage_that_exceeds_total_budget(
    openai_adapter_factory: _OpenAIAdapterFactory,
    openai_log_spy: _OpenAILogSpy,
    snapshot: SnapshotAssertion,
    usage_budget_transport: httpx.MockTransport,
) -> None:
    """Reject provider budget failures and emit stable structured diagnostics."""
    metrics = RecordingMetrics()
    async with openai_adapter_factory(
        transport=usage_budget_transport,
        chars_per_token=2.5,
        metrics=metrics,
    ) as adapter:
        with pytest.raises(LLMTokenBudgetExceededError, match="total token budget"):
            await adapter.generate(_OVER_BUDGET_USAGE_REQUEST)

    expected_counters = [
        (
            "llm.provider_request",
            {"operation": "chat_completions", "outcome": "success"},
        ),
        ("openai_adapter.usage_budget_exceeded", {"reason": "total"}),
    ]
    assert metrics.counters == expected_counters, metrics.counters
    assert openai_log_spy.messages == snapshot, (
        "each usage rejection log payload must match its recorded snapshot"
    )


@pytest.mark.asyncio
async def test_generate_counts_total_preflight_rejection(
    openai_adapter_factory: _OpenAIAdapterFactory,
    openai_json_response: _OpenAIJsonResponseBuilder,
    openai_log_spy: _OpenAILogSpy,
) -> None:
    """Report the total limit when it is the first one the estimate exceeds."""
    metrics = RecordingMetrics()
    transport = httpx.MockTransport(lambda _r: openai_json_response({}))
    request = LLMRequest(
        model="gpt-4o-mini",
        prompt="Draft the episode opener.",
        token_budget=LLMTokenBudget(
            max_input_tokens=400, max_output_tokens=200, max_total_tokens=100
        ),
    )
    async with openai_adapter_factory(transport=transport, metrics=metrics) as adapter:
        with pytest.raises(LLMTokenBudgetExceededError, match="total token budget"):
            await adapter.generate(request)

    assert metrics.counters == [
        ("openai_adapter.preflight_budget_exceeded", {"reason": "total"})
    ], metrics.counters
    [message] = openai_log_spy.messages
    assert "projected_total_tokens" in json.loads(message), message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "token_budget"),
    [
        ("input", LLMTokenBudget(max_input_tokens=150, max_output_tokens=200)),
        ("output", LLMTokenBudget(max_input_tokens=400, max_output_tokens=50)),
    ],
    ids=["input", "output"],
)
async def test_generate_counts_first_exceeded_usage_limit(
    openai_adapter_factory: _OpenAIAdapterFactory,
    openai_json_response: _OpenAIJsonResponseBuilder,
    reason: str,
    token_budget: LLMTokenBudget,
) -> None:
    """Label the usage rejection counter with the limit that was exceeded."""
    metrics = RecordingMetrics()
    transport = httpx.MockTransport(
        lambda _r: openai_json_response(_OVER_BUDGET_USAGE_PAYLOAD)
    )
    async with openai_adapter_factory(transport=transport, metrics=metrics) as adapter:
        with pytest.raises(LLMTokenBudgetExceededError, match=f"{reason} token budget"):
            await adapter.generate(
                LLMRequest(
                    model="gpt-4o-mini",
                    prompt="Draft the episode opener.",
                    token_budget=token_budget,
                )
            )

    assert metrics.counters[-1] == (
        "openai_adapter.usage_budget_exceeded",
        {"reason": reason},
    ), metrics.counters


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "response_payload"),
    [
        (
            "chat_completions",
            {
                "id": "chatcmpl-usage-missing",
                "model": "gpt-4o-mini",
                "choices": [{"message": {"content": "No usage included."}}],
            },
        ),
        (
            "chat_completions",
            {
                "id": "chatcmpl-usage-incomplete",
                "model": "gpt-4o-mini",
                "choices": [{"message": {"content": "Only total tokens."}}],
                "usage": {"total_tokens": 10},
            },
        ),
        (
            "responses",
            {
                "id": "resp_usage_missing",
                "model": "gpt-4.1-mini",
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "No responses usage included.",
                            }
                        ],
                    }
                ],
            },
        ),
    ],
)
async def test_generate_rejects_budgeted_responses_without_concrete_usage_counts(
    operation: str,
    response_payload: dict[str, object],
    openai_adapter_factory: _OpenAIAdapterFactory,
    openai_json_response: _OpenAIJsonResponseBuilder,
) -> None:
    """Budget enforcement requires concrete input/output usage counts."""
    async with openai_adapter_factory(
        transport=httpx.MockTransport(
            lambda _r: openai_json_response(response_payload)
        ),
        provider_operation=operation,
    ) as adapter:
        with pytest.raises(
            LLMProviderResponseError,
            match="usage",
        ):
            await adapter.generate(_build_budget_request(operation=operation))

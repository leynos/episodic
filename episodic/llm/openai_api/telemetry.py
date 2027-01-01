"""Observe provider calls and budget rejections with bounded labels.

This module supplies the span, counter, latency and error-event instrumentation
for the OpenAI-compatible adapter: each provider attempt, the retry loop as a
whole, each response validation, and each token-budget rejection.
`_provider_failure_outcome` maps every failure to one of a fixed set of outcome
and category labels, so metric labels stay bounded. The retry policy itself
remains in ``episodic.llm.openai_api.adapter``, and the budget checks remain in
``utils_preflight`` and ``utils_usage``. A usage detail error is reported as
``provider.usage_details_invalid``, which is why this module imports
`OpenAIUsageDetailError` from ``episodic.llm.openai_validation``.
"""

import asyncio
import contextlib
import typing as typ

import httpx
from tenacity import RetryError

from episodic.llm.openai_api.utils_logging import _log_error_event
from episodic.llm.openai_validation import OpenAIUsageDetailError
from episodic.llm.ports import (
    LLMDeadlineExceededError,
    LLMProviderResponseError,
    LLMTransientProviderError,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.observability import MetricsPort, MonotonicClockPort, TracerPort


def _provider_failure_outcome(
    error: BaseException | None,
) -> tuple[str, str]:
    """Classify a failure, or an exhausted attempt's absent one, into fixed labels."""
    match error:
        case asyncio.CancelledError():
            return "cancelled", "provider.cancelled"
        case httpx.TimeoutException():
            return "timeout", "provider.timeout"
        case LLMDeadlineExceededError():
            return "error", "provider.deadline_exceeded"
        case httpx.TransportError() | LLMTransientProviderError():
            return "retry", "provider.transient"
        case LLMProviderResponseError():
            return "error", "provider.response_invalid"
        case _:
            return "error", "provider.unexpected_error"


@contextlib.contextmanager
def _observe_provider_attempt(
    tracer: TracerPort,
    metrics: MetricsPort,
    clock: MonotonicClockPort,
    operation: str,
) -> cabc.Generator[None]:
    """Record one span, counter and duration for one send and decode attempt."""
    started = clock.monotonic_seconds()
    with tracer.start_span(
        "llm.provider_request", attributes={"operation": operation}
    ) as span:
        outcome = "success"
        failure_category = None
        try:
            yield
        except BaseException as exc:
            outcome, failure_category = _provider_failure_outcome(exc)
            raise
        finally:
            span.set_attribute("outcome", outcome)
            labels = {"operation": operation, "outcome": outcome}
            if failure_category is not None:
                span.set_attribute("failure_category", failure_category)
                labels["failure_category"] = failure_category
            metrics.increment_counter("llm.provider_request", labels=labels)
            metrics.observe_latency_ms(
                "llm.provider_request.duration_ms",
                (clock.monotonic_seconds() - started) * 1000.0,
                labels={"operation": operation, "outcome": outcome},
            )


@contextlib.contextmanager
def _observe_provider_retries(
    tracer: TracerPort,
    metrics: MetricsPort,
    *,
    operation: str,
    max_attempts: int,
) -> cabc.Generator[None]:
    """Record one span for the retry loop, and report its exhaustion."""
    with tracer.start_span(
        "llm.provider_retries", attributes={"operation": operation}
    ) as span:
        try:
            yield
        except RetryError as exc:
            last = exc.last_attempt.exception()
            _, category = _provider_failure_outcome(last)
            span.set_attribute("outcome", "exhausted")
            span.set_attribute("failure_category", category)
            event = "openai_adapter.retries_exhausted"
            _log_error_event(
                event,
                max_attempts=max_attempts,
                last_error_type=type(last).__name__ if last is not None else "unknown",
            )
            metrics.increment_counter(
                event,
                labels={"operation": operation, "failure_category": category},
            )
            raise
        except BaseException as exc:
            outcome, category = _provider_failure_outcome(exc)
            span.set_attribute("outcome", outcome)
            span.set_attribute("failure_category", category)
            raise
        span.set_attribute("outcome", "success")


def _record_budget_rejection(
    metrics: MetricsPort,
    event: str,
    *,
    reason: str,
    **fields: object,
) -> None:
    """Log and count one budget rejection under its first exceeded limit."""
    _log_error_event(event, reason=reason, **fields)
    metrics.increment_counter(event, labels={"reason": reason})


@contextlib.contextmanager
def _observe_response_validation(
    tracer: TracerPort,
    metrics: MetricsPort,
    operation: str,
) -> cabc.Generator[None]:
    """Record one validation span, and count a rejected provider response."""
    with tracer.start_span(
        "llm.provider_response_validation", attributes={"operation": operation}
    ) as span:
        try:
            yield
        except LLMProviderResponseError as exc:
            failure_category = (
                "provider.usage_details_invalid"
                if isinstance(exc.__cause__, OpenAIUsageDetailError)
                else "provider.response_invalid"
            )
            span.set_attribute("outcome", "error")
            span.set_attribute("failure_category", failure_category)
            metrics.increment_counter(
                "llm.provider_validation",
                labels={
                    "operation": operation,
                    "outcome": "error",
                    "failure_category": failure_category,
                },
            )
            raise
        span.set_attribute("outcome", "success")

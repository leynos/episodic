"""Observe provider attempts and responses with bounded failure labels.

This module supplies the span, counter, and latency instrumentation that
``episodic.llm.openai_api.adapter`` uses for each provider attempt and each
response validation. `_provider_failure_outcome` maps every failure to one of a
fixed set of outcome and category labels, so metric labels stay bounded. The
retry loop and its ``llm.provider_retries`` span remain in the adapter. A usage
detail error is reported as ``provider.usage_details_invalid``, which is why this
module imports `OpenAIUsageDetailError` from ``episodic.llm.openai_validation``.
"""

import asyncio
import contextlib
import typing as typ

import httpx

from episodic.llm.openai_validation import OpenAIUsageDetailError
from episodic.llm.ports import LLMProviderResponseError, LLMTransientProviderError

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.observability import MetricsPort, MonotonicClockPort, TracerPort


def _provider_failure_outcome(
    error: BaseException | None,
) -> tuple[str, str]:
    """Classify known provider failures into fixed telemetry labels."""
    match error:
        case asyncio.CancelledError():
            return "cancelled", "provider.cancelled"
        case httpx.TimeoutException():
            return "timeout", "provider.timeout"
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

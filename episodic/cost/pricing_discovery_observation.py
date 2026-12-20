"""Tracing, latency, and transition logs for pricing discovery.

Span names are a fixed vocabulary and span attributes carry only the operation,
the configured binding name, and bounded outcome or failure-category values.
URIs, headers, credentials, and document bodies never enter these signals.
"""

import dataclasses as dc
import typing as typ

from episodic.cost.pricing_discovery_ports import (
    PricingDiscoveryRefusalError,
    PricingDocumentFetchError,
)
from episodic.logging import log_error, log_info, log_warning
from episodic.observability import NoopMetrics, NoopTracer, PerfCounterClock
from episodic.operation_observation import OperationObservation

if typ.TYPE_CHECKING:
    from episodic.cost.pricing_refresh_state import RefreshOutcome
    from episodic.logging import LoggerHandle
    from episodic.observability import MetricsPort, MonotonicClockPort, TracerPort

FETCH_OPERATION = "pricing_discovery.fetch"
DISCOVER_OPERATION = "pricing_discovery.discover"
REFRESH_OPERATION = "pricing_discovery.refresh_pass"


class _ClassifiedOperation(OperationObservation):
    """Operation observation that classifies discovery failures by category."""

    __slots__ = ()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object,
    ) -> bool:
        """Classify known failures before delegating span completion."""
        if exc_value is not None and self.failure_category is None:
            category = _failure_category(exc_value)
            if category is not None:
                self.failed(category)
        return super().__exit__(exc_type, exc_value, traceback)


def _failure_category(exc_value: BaseException) -> str | None:
    """Return the bounded failure category for a discovery exception."""
    match exc_value:
        case PricingDocumentFetchError() | PricingDiscoveryRefusalError():
            return exc_value.category
        case TimeoutError():
            return "timeout"
        case _:
            return None


@dc.dataclass(frozen=True, slots=True)
class PricingDiscoveryObservation:
    """Observability collaborators shared by discovery sources and refresher.

    Attributes
    ----------
    tracer : TracerPort
        Span sink for outbound fetches, per-binding discovery, and passes.
    metrics : MetricsPort
        Latency sink for the same operations.
    monotonic_clock : MonotonicClockPort
        Clock used to measure elapsed operation time.
    """

    tracer: TracerPort = dc.field(default_factory=NoopTracer)
    metrics: MetricsPort = dc.field(default_factory=NoopMetrics)
    monotonic_clock: MonotonicClockPort = dc.field(default_factory=PerfCounterClock)

    def operation(
        self,
        span_name: str,
        *,
        binding: str | None = None,
    ) -> OperationObservation:
        """Return an observation with bounded binding labels and attributes.

        Parameters
        ----------
        span_name : str
            One of the module's fixed operation names.
        binding : str or None, optional
            Configured binding name, or ``None`` for a pass-level operation.

        Returns
        -------
        OperationObservation
            Context manager that records one span and one latency value.
        """
        labels = {} if binding is None else {"binding": binding}
        return _ClassifiedOperation(
            tracer=self.tracer,
            metrics=self.metrics,
            clock=self.monotonic_clock,
            span_name=span_name,
            labels=labels,
            span_attributes=labels,
        )


@dc.dataclass(frozen=True, slots=True)
class RefreshTransition:
    """Fields needed to log one binding transition and churn block.

    Attributes
    ----------
    binding_name : str
        Configured binding name that changed.
    event : str or None
        Transition kind from ``transition_kind``, or ``None`` when unchanged.
    outcome : RefreshOutcome
        Classified refresh outcome for the attempt.
    elapsed_seconds : float
        Monotonic seconds spent discovering the binding.
    retry_attempt : int
        Consecutive transient failure streak after this attempt, starting at 1.
    """

    binding_name: str
    event: str | None
    outcome: RefreshOutcome
    elapsed_seconds: float
    retry_attempt: int = 0


def log_refresh_outcome(
    logger: LoggerHandle,
    transition: RefreshTransition,
) -> None:
    """Log a discovery transition and any churn-breaker block."""
    match transition.event:
        case "fresh":
            log_info(
                logger,
                "pricing_discovery binding %s is fresh after %.3fs",
                transition.binding_name,
                transition.elapsed_seconds,
            )
        case "stale":
            log_warning(
                logger,
                ("pricing_discovery binding %s is stale after %.3fs (attempt %d): %s"),
                transition.binding_name,
                transition.elapsed_seconds,
                transition.retry_attempt,
                transition.outcome.category,
            )
        case "refused":
            log_error(
                logger,
                "pricing_discovery binding %s refused after %.3fs: %s",
                transition.binding_name,
                transition.elapsed_seconds,
                transition.outcome.category,
            )
    if transition.outcome.churn_blocked:
        log_error(
            logger,
            "pricing_discovery binding %s churn breaker: %s",
            transition.binding_name,
            transition.outcome.detail or transition.outcome.category,
        )

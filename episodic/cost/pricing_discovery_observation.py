"""Tracing, latency, transition logs, and refresher observation.

Span names are a fixed vocabulary and span attributes carry only the operation,
the configured binding name, and bounded outcome or failure-category values.
URIs, headers, credentials, and document bodies never enter these signals.
`PricingRefreshObserver` records refresh outcomes, pass health, last-success
age, staleness alarms, and revision-ledger metrics on behalf of the refresher.
"""

import dataclasses as dc
import typing as typ

from episodic.cost.pricing_discovery_ports import (
    BindingStatus,
    PricingDiscoveryRefusalError,
    PricingDocumentFetchError,
)
from episodic.cost.pricing_refresh_state import transition_kind
from episodic.logging import get_logger, log_error, log_info, log_warning
from episodic.observability import NoopMetrics, NoopTracer, PerfCounterClock
from episodic.operation_observation import OperationObservation

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt

    from episodic.cost.discovering_catalogue import BindingState
    from episodic.cost.pricing_discovery_ports import EvaluatorPricingBinding
    from episodic.cost.pricing_refresh_state import BindingSchedule, RefreshOutcome
    from episodic.logging import LoggerHandle
    from episodic.observability import MonotonicClockPort, TracerPort, ValueMetricsPort

FETCH_OPERATION = "pricing_discovery.fetch"
DISCOVER_OPERATION = "pricing_discovery.discover"
REFRESH_OPERATION = "pricing_discovery.refresh_pass"

logger = get_logger(__name__)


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
    metrics : ValueMetricsPort
        Counter, latency, and value sink for discovery operations.
    monotonic_clock : MonotonicClockPort
        Clock used to measure elapsed operation time.
    """

    tracer: TracerPort = dc.field(default_factory=NoopTracer)
    metrics: ValueMetricsPort = dc.field(default_factory=NoopMetrics)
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
class RefreshOutcomeObservation:
    """Fields the observer records for one binding refresh attempt."""

    binding_name: str
    previous: BindingState
    updated: BindingState
    outcome: RefreshOutcome
    elapsed_seconds: float
    retry_attempt: int


@dc.dataclass(frozen=True, slots=True)
class RefreshPassObservation:
    """Fields the observer records for one completed refresher pass."""

    bindings: tuple[EvaluatorPricingBinding, ...]
    states: cabc.Mapping[str, BindingState]
    schedules: cabc.Mapping[str, BindingSchedule]
    started_at: dt.datetime
    now: dt.datetime
    max_staleness_seconds: float


class RefreshObserver(typ.Protocol):
    """Narrow observability surface injected into the pricing refresher."""

    def record_outcome(self, record: RefreshOutcomeObservation) -> None:
        """Record one binding outcome and any transition log."""
        raise NotImplementedError

    def record_pass(self, record: RefreshPassObservation) -> frozenset[str]:
        """Record pass health and age; return bindings to mark stale-alerted."""
        raise NotImplementedError

    def record_crash(self) -> None:
        """Record an unexpected pass crash."""
        raise NotImplementedError

    def record_revision_created(self, binding_name: str) -> None:
        """Record one newly created revision."""
        raise NotImplementedError

    def record_revision_reverted(self, binding_name: str) -> None:
        """Record one candidate reverted to older content."""
        raise NotImplementedError

    def record_revision_duplicates(self, binding_name: str, count: int) -> None:
        """Record duplicate rows discovered by a revision reload."""
        raise NotImplementedError


class PricingRefreshObserver:
    """Record refresher outcomes, pass health, age, staleness, and revisions."""

    def __init__(self, observation: PricingDiscoveryObservation) -> None:
        """Store the shared observation sinks."""
        self._observation = observation

    def record_outcome(self, record: RefreshOutcomeObservation) -> None:
        """Increment outcome metrics and log a transition when one occurred."""
        outcome = record.outcome
        label = (
            "churn"
            if outcome.churn_blocked
            else "success"
            if outcome.success
            else "transient"
            if outcome.transient
            else "permanent"
        )
        self._observation.metrics.increment_counter(
            "pricing_discovery_refresh_total",
            labels={
                "binding": record.binding_name,
                "outcome": label,
                "category": outcome.category,
            },
        )
        log_refresh_outcome(
            logger,
            RefreshTransition(
                binding_name=record.binding_name,
                event=transition_kind(record.previous, record.updated),
                outcome=outcome,
                elapsed_seconds=record.elapsed_seconds,
                retry_attempt=record.retry_attempt,
            ),
        )

    def record_pass(self, record: RefreshPassObservation) -> frozenset[str]:
        """Emit pass health, last-success ages, and stale-period alarms."""
        metrics = self._observation.metrics
        metrics.increment_counter(
            "pricing_discovery_pass_total",
            labels={"outcome": "completed"},
        )
        newly_alerted: set[str] = set()
        for binding in record.bindings:
            state = record.states[binding.name]
            if state.last_success_at is not None:
                age = (record.now - state.last_success_at).total_seconds()
                metrics.observe_value(
                    "pricing_discovery_last_success_age_seconds",
                    max(0.0, age),
                    labels={"binding": binding.name},
                )
            schedule = record.schedules[binding.name]
            if schedule.staleness_alerted or state.status is not BindingStatus.STALE:
                continue
            anchor = state.last_success_at or record.started_at
            age = (record.now - anchor).total_seconds()
            if age <= record.max_staleness_seconds:
                continue
            log_error(
                logger,
                "pricing_discovery binding %s is stale for %.0f seconds",
                binding.name,
                age,
            )
            newly_alerted.add(binding.name)
        return frozenset(newly_alerted)

    def record_crash(self) -> None:
        """Increment the crashed-pass counter."""
        self._observation.metrics.increment_counter(
            "pricing_discovery_pass_total",
            labels={"outcome": "crashed"},
        )

    def record_revision_created(self, binding_name: str) -> None:
        """Increment the created-revision counter for a binding."""
        self._observation.metrics.increment_counter(
            "pricing_discovery_revisions_created_total",
            labels={"binding": binding_name},
        )

    def record_revision_reverted(self, binding_name: str) -> None:
        """Increment the reverted-revision counter for a binding."""
        self._observation.metrics.increment_counter(
            "pricing_revision_reverted_total",
            labels={"binding": binding_name},
        )

    def record_revision_duplicates(self, binding_name: str, count: int) -> None:
        """Increment the duplicate-revision counter once per duplicate row."""
        for _ in range(count):
            self._observation.metrics.increment_counter(
                "pricing_revision_duplicates_total",
                labels={"binding": binding_name},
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

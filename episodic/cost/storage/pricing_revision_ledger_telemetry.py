"""Bounded spans and latency observations for the pricing revision ledger.

`PricingRevisionLedgerTelemetry` creates one operation observation per ledger
storage step. Spans and latency labels carry only the fixed operation name, a
bounded outcome, and a bounded failure category; subjects and document content
never enter these signals.
"""

import typing as typ

from episodic.cost.pricing_discovery_ports import PricingLedgerUnavailableError
from episodic.cost.pricing_snapshot_ports import PricingSnapshotIntegrityError
from episodic.observability import NoopMetrics, NoopTracer, PerfCounterClock
from episodic.operation_observation import OperationObservation

if typ.TYPE_CHECKING:
    from episodic.observability import MetricsPort, MonotonicClockPort, TracerPort

REVISIONS_OPERATION = "pricing_revision.revisions"
SUBJECT_LOCK_OPERATION = "pricing_revision.subject_lock"
LATEST_OPERATION = "pricing_revision.latest"
COUNT_RECENT_OPERATION = "pricing_revision.count_recent"
RECORD_OPERATION = "pricing_revision.record"


def _failure_category(exc_value: BaseException) -> str | None:
    """Return the bounded failure category for a ledger exception."""
    match exc_value:
        case PricingLedgerUnavailableError():
            return "ledger_unavailable"
        case PricingSnapshotIntegrityError():
            return "ledger_integrity"
        case _:
            return None


class PricingRevisionLedgerTelemetry:
    """Create bounded operation observations for revision-ledger storage."""

    def __init__(
        self,
        *,
        metrics: MetricsPort | None = None,
        tracer: TracerPort | None = None,
        clock: MonotonicClockPort | None = None,
    ) -> None:
        """Store telemetry sinks and the monotonic clock.

        Parameters
        ----------
        metrics : MetricsPort or None, optional
            Latency sink; defaults to `NoopMetrics`.
        tracer : TracerPort or None, optional
            Span sink; defaults to `NoopTracer`.
        clock : MonotonicClockPort or None, optional
            Elapsed-time source; defaults to `PerfCounterClock`.
        """
        self._metrics: MetricsPort = metrics if metrics is not None else NoopMetrics()
        self._tracer: TracerPort = tracer if tracer is not None else NoopTracer()
        self._clock: MonotonicClockPort = (
            clock if clock is not None else PerfCounterClock()
        )

    def operation(self, span_name: str) -> OperationObservation:
        """Return an observation for one fixed ledger operation name.

        Parameters
        ----------
        span_name : str
            One of the module's fixed operation constants; callers must not
            pass arbitrary or subject-derived names.

        Returns
        -------
        OperationObservation
            Context manager that records one span and one latency metric for
            the named operation, classifying ledger failures by category.
        """
        return OperationObservation(
            tracer=self._tracer,
            metrics=self._metrics,
            clock=self._clock,
            span_name=span_name,
            classifier=_failure_category,
        )

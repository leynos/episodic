"""Bounded metric recording for generation-run recovery sweeps."""

import dataclasses as dc
import typing as typ

from episodic.observability import (  # ruff: ignore[typing-only-first-party-import] - dataclass annotation is evaluated at runtime.
    ValueMetricsPort,
)

if typ.TYPE_CHECKING:
    from episodic.generation.run_recovery_report import RecoveryReport

_METRIC_SWEEPS = "generation_run_recovery_sweeps_total"
_METRIC_RECLAIMED = "generation_run_recovery_reclaimed_total"
_METRIC_STUCK = "generation_run_stuck"


class ReportObserver(typ.Protocol):
    """Observer notified once with the final report of a sweep."""

    def observe(self, report: RecoveryReport) -> None:
        """Record one final sweep report.

        Parameters
        ----------
        report : RecoveryReport
            Final report after alerting and interruption outcomes are applied.
        """
        ...


@dc.dataclass(frozen=True, slots=True)
class RecoveryMetrics:
    """Record recovery sweep counters and gauges through a metrics port.

    Attributes
    ----------
    sink : ValueMetricsPort
        Metrics sink receiving bounded labels only, never run identifiers.
    """

    sink: ValueMetricsPort

    def record_reclaimed(self, count: int) -> None:
        """Increment the reclaimed-run counter for one committed batch."""
        for _ in range(count):
            self.sink.increment_counter(_METRIC_RECLAIMED, labels={})

    def observe(self, report: RecoveryReport) -> None:
        """Record the final sweep report as stuck gauges and outcome counters.

        Parameters
        ----------
        report : RecoveryReport
            Final report after alerting and interruption outcomes are applied.
        """
        for reason, reason_report in report.stuck.items():
            self.sink.observe_value(
                _METRIC_STUCK,
                float(reason_report.count),
                labels={"reason": reason.value},
            )
        self.sink.increment_counter(
            _METRIC_SWEEPS,
            labels={
                "outcome": report.outcome.value,
                "mode": report.mode.value,
            },
        )


__all__ = ["RecoveryMetrics", "ReportObserver"]

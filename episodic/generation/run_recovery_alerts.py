"""Alert port and default logging adapter for generation-run recovery.

The sweep's fourth phase publishes its report through this port. In this
milestone the only adapter writes a count-only summary through the logging
port, so recovery findings appear in the process log without yet depending on
an external alert provider. Run identifiers stay out of the log record.
"""

import dataclasses as dc
import typing as typ

from episodic.canonical.generation_run_liveness import StuckReason
from episodic.generation.run_recovery_report import RecoveryOutcome, RecoveryReport
from episodic.logging import log_event


class RecoveryAlertPort(typ.Protocol):
    """Port the sweep calls after building its report."""

    async def publish(self, report: RecoveryReport) -> None:
        """Publish one completed recovery report."""
        ...


@dc.dataclass(frozen=True, slots=True)
class LoggingRecoveryAlertAdapter:
    """Publish recovery summaries through the logging port without run IDs."""

    async def publish(  # ruff: ignore[no-self-use] - must match RecoveryAlertPort's instance method.
        self,
        report: RecoveryReport,
    ) -> None:
        """Log count-only report fields at a severity matching the outcome."""
        level = (
            "warning"
            if report.outcome
            in {
                RecoveryOutcome.ERROR,
                RecoveryOutcome.INCOMPLETE,
                RecoveryOutcome.INTERRUPTED,
            }
            else "info"
        )
        log_event(
            level,
            "generation_run_recovery.alert",
            outcome=report.outcome.value,
            mode=report.mode.value,
            observation_complete=report.observation_complete,
            non_terminal=report.non_terminal,
            reclaimable=report.reclaimable,
            reclaimed=report.reclaimed,
            backlog_count=report.backlog.count,
            backlog_overdue=report.backlog.overdue,
            unledgered_drafts=report.unledgered_drafts,
            stuck_pending_unclaimed=report.stuck[StuckReason.PENDING_UNCLAIMED].count,
            stuck_review_overdue=report.stuck[StuckReason.REVIEW_OVERDUE].count,
            stuck_unleased=report.stuck[StuckReason.UNLEASED].count,
        )


__all__ = [
    "LoggingRecoveryAlertAdapter",
    "RecoveryAlertPort",
]

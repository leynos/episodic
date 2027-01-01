"""Post-commit observation for a terminal generation-run failure write.

The metric and log line describe a committed failure only, so they are
separated from the failure writer and called once the terminal transaction
commits.
"""

import dataclasses as dc
import typing as typ

from episodic.canonical.domain import GenerationRunStatus
from episodic.logging import get_logger, log_error, log_info

if typ.TYPE_CHECKING:
    import uuid

    from episodic.generation.launcher_support import ClaimToken, Failure
    from episodic.observability import ValueMetricsPort

logger = get_logger(__name__)

_METRIC_TERMINAL_STATES = "generation_run_terminal_total"
_METRIC_DRAFT_ERRORS = "generation_run_draft_errors_total"

__all__ = ["CommittedFailure", "notify_committed_failure"]


@dc.dataclass(frozen=True, slots=True)
class CommittedFailure:
    """A committed failure write handed to post-commit observation.

    Attributes
    ----------
    run_id : uuid.UUID
        The run that is now terminal.
    failure : Failure
        The classified failure that was written.
    token : ClaimToken
        The authority the write used.
    """

    run_id: uuid.UUID
    failure: Failure
    token: ClaimToken


def notify_committed_failure(
    metrics: ValueMetricsPort,
    committed: CommittedFailure,
) -> None:
    """Record the terminal metric and log line for a committed failure."""
    run_id = committed.run_id
    failure = committed.failure
    metrics.increment_counter(
        _METRIC_TERMINAL_STATES,
        labels={
            "status": GenerationRunStatus.FAILED.value,
            "error_category": failure.category,
        },
    )
    if failure.is_draft_error:
        metrics.increment_counter(
            _METRIC_DRAFT_ERRORS,
            labels={"error_category": failure.category},
        )
    log_failure = log_error if failure.is_draft_error else log_info
    log_failure(
        logger,
        "generation_run_launcher.failed run_id=%s category=%s",
        run_id,
        failure.category,
    )

"""Caller-owned failure write with retention reported on the caller's claim.

:class:`~episodic.generation.launcher_failure.GenerationRunFailurePersistence`
records a terminal failure and returns its result. The caller owns its
:class:`~episodic.generation.launcher_support.RunClaim`, so applying the
writer's retention outcome to that claim (and leaving it untouched when the
write raises) lives here instead of inside the writer.
"""

import dataclasses as dc
import typing as typ

from episodic.generation.launcher_failure_notify import (
    CommittedFailure,
    notify_committed_failure,
)

if typ.TYPE_CHECKING:
    import uuid

    from episodic.generation.launcher_session_steps import FailureSteps
    from episodic.generation.launcher_support import (
        ClaimToken,
        DraftFailure,
        Failure,
        FailureWriteResult,
        RunClaim,
    )
    from episodic.generation.retained_draft_usage import RetainedDraftUsage
    from episodic.observability import ValueMetricsPort

__all__ = [
    "OwnedFailure",
    "record_owned_failure",
    "send_committed_notification",
]


@dc.dataclass(frozen=True, slots=True)
class OwnedFailure:
    """Caller-owned failure write inputs.

    Attributes
    ----------
    run_id : uuid.UUID
        Run to fail.
    failure : Failure
        Classified failure to persist.
    claim : RunClaim
        Invoking attempt's claim record; its ``usage_retained`` field is set
        to the writer's reported retention.
    draft : DraftFailure
        Billable draft and usage hold, if the provider call returned one.
    """

    run_id: uuid.UUID
    failure: Failure
    claim: RunClaim
    draft: DraftFailure


async def record_owned_failure(
    failures: FailureSteps,
    retained_usage: RetainedDraftUsage | None,
    owned: OwnedFailure,
) -> FailureWriteResult:
    """Record a terminal failure, reporting retention on the caller's claim.

    Parameters
    ----------
    failures : FailureSteps
        Failure writer performing the terminal transaction.
    retained_usage : RetainedDraftUsage | None
        Retention tracker consulted when the write raises, so the caller's
        claim still reflects a draft left behind for a later retry.
    owned : OwnedFailure
        Run, failure, claim, and draft for the terminal write.

    Returns
    -------
    FailureWriteResult
        Whether the write committed, its authority token, and retained state.
    """
    try:
        result = await failures.record_failure(
            owned.run_id,
            owned.failure,
            claim=owned.claim,
            draft=owned.draft,
        )
    except BaseException:
        owned.claim.usage_retained = retained_usage is not None and (
            retained_usage.has_draft(owned.run_id)
        )
        raise
    owned.claim.usage_retained = result.usage_retained
    return result


def send_committed_notification(
    metrics: ValueMetricsPort,
    run_id: uuid.UUID,
    failure: Failure,
    token: ClaimToken,
) -> None:
    """Record the metric and log line for one committed failure write.

    Parameters
    ----------
    metrics : ValueMetricsPort
        Sink receiving the terminal and draft-error counters.
    run_id : uuid.UUID
        Run that is now terminal.
    failure : Failure
        Classified failure that was written.
    token : ClaimToken
        Authority the committed write used.
    """
    notify_committed_failure(
        metrics,
        CommittedFailure(run_id=run_id, failure=failure, token=token),
    )

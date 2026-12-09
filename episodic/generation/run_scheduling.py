"""Launch scheduling and failure recording for generation runs.

A launcher admits work before it allocates a task, so a rejected launch leaves
a persisted run that no worker will ever pick up. Recording that failure is the
caller's job, and it must be the same job for the ingestion and regeneration
creation routes. Keeping the policy here makes both routes share one definition
of when a scheduling failure becomes a terminal run.
"""

import collections.abc as cabc
import dataclasses as dc
import typing as typ

from episodic.canonical.domain import GenerationRun, GenerationRunStatus
from episodic.canonical.generation_run_errors import (
    RunAlreadyTerminal,
    RunNotFound,
    RunStatusConflict,
)
from episodic.canonical.generation_run_ports import GenerationRunStatusUpdate
from episodic.generation.launcher import (
    GenerationRunAdmissionError,
    GenerationRunLauncher,
)
from episodic.generation.run_creation_errors import LaunchFailureRecordingError
from episodic.logging import get_logger, log_info, log_warning
from episodic.runtime_providers import Clock, utc_now

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

type UnitOfWorkFactory = cabc.Callable[[], CanonicalUnitOfWork]

logger = get_logger(__name__)


@dc.dataclass(frozen=True, slots=True)
class LaunchFailure:
    """A scheduling failure to record on a persisted run.

    Attributes
    ----------
    message
        Failure detail retained on the run.
    category
        Stable failure classification such as ``launcher.overloaded``.
    """

    message: str
    category: str


async def record_launch_failure(
    uow_factory: UnitOfWorkFactory,
    run_id: uuid.UUID,
    failure: LaunchFailure,
    *,
    clock: Clock = utc_now,
) -> None:
    """Mark a still-pending run failed for a scheduling failure.

    The write is conditional on the run's status at write time. A run that has
    already been claimed for execution, or has reached a terminal state, is
    left unchanged; its worker owns the lifecycle from that point.

    Parameters
    ----------
    uow_factory
        Callable producing the recording transaction.
    run_id
        Persisted run whose scheduling failed.
    failure
        Failure detail and its stable classification.
    clock
        UTC timestamp seam for the terminal timestamp.
    """
    now = clock()
    async with uow_factory() as uow:
        try:
            await uow.generation_runs.update_run_status(
                run_id,
                update=GenerationRunStatusUpdate(
                    status=GenerationRunStatus.FAILED,
                    current_node=None,
                    ended_at=now,
                    error_message=failure.message,
                    error_category=failure.category,
                    expected_status=GenerationRunStatus.PENDING,
                ),
            )
        except RunAlreadyTerminal:
            log_warning(
                logger,
                "generation_run.launch_failure_skipped run_id=%s reason=terminal",
                run_id,
            )
            await uow.rollback()
        except RunNotFound:
            log_warning(
                logger,
                "generation_run.launch_failure_skipped run_id=%s reason=missing",
                run_id,
            )
            await uow.rollback()
        except RunStatusConflict:
            log_warning(
                logger,
                "generation_run.launch_failure_skipped run_id=%s reason=status_changed",
                run_id,
            )
            await uow.rollback()
        else:
            log_info(
                logger,
                "generation_run.launch_failure_recorded run_id=%s category=%s",
                run_id,
                failure.category,
            )
            await uow.commit()


async def launch_pending_run(
    uow_factory: UnitOfWorkFactory,
    run: GenerationRun,
    *,
    launcher: GenerationRunLauncher,
    clock: Clock = utc_now,
) -> None:
    """Offer a pending run to the launcher, recording scheduling failures.

    A running or terminal reused run is never relaunched: its durable
    execution claim has already been decided.

    Parameters
    ----------
    uow_factory
        Callable producing the failure-recording transaction.
    run
        Run returned by creation or durable reuse.
    launcher
        Configured launcher that admits and schedules the run.
    clock
        UTC timestamp seam for a recorded terminal failure.

    Raises
    ------
    GenerationRunAdmissionError
        If bounded admission rejects the run; it is recorded as
        ``launcher.overloaded`` before propagating.
    """
    if run.status is not GenerationRunStatus.PENDING:
        return
    try:
        await launcher.launch(run.id)
    except GenerationRunAdmissionError as exc:
        await _record_failure_or_raise(
            uow_factory,
            run.id,
            LaunchFailure(message=str(exc), category="launcher.overloaded"),
            clock=clock,
        )
        raise
    except Exception as exc:
        await _record_failure_or_raise(
            uow_factory,
            run.id,
            LaunchFailure(message=str(exc), category="launcher.scheduling"),
            clock=clock,
        )
        raise


async def _record_failure_or_raise(
    uow_factory: UnitOfWorkFactory,
    run_id: uuid.UUID,
    failure: LaunchFailure,
    *,
    clock: Clock,
) -> None:
    """Record a launch failure, preserving its category if recording fails."""
    try:
        await record_launch_failure(uow_factory, run_id, failure, clock=clock)
    except Exception as exc:
        raise LaunchFailureRecordingError(
            run_id,
            category=failure.category,
            message=str(exc),
        ) from exc

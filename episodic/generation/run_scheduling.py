"""Launch scheduling and failure recording for generation runs.

A launcher admits work before it allocates a task, so a rejected launch leaves
a persisted run that no worker will ever pick up. Recording that failure is the
caller's job, and it must be the same job for the ingestion and regeneration
creation routes. Keeping the policy here makes both routes share one definition
of when a scheduling failure becomes a terminal run.
"""

import collections.abc as cabc
import datetime as dt
import typing as typ

from episodic.canonical.domain import GenerationRun, GenerationRunStatus
from episodic.canonical.generation_run_errors import RunAlreadyTerminal, RunNotFound
from episodic.canonical.generation_run_ports import GenerationRunStatusUpdate
from episodic.generation.launcher import (
    GenerationRunAdmissionError,
    GenerationRunLauncher,
)

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

type Clock = cabc.Callable[[], dt.datetime]
type UnitOfWorkFactory = cabc.Callable[[], CanonicalUnitOfWork]


def _utc_now() -> dt.datetime:
    """Return the current UTC timestamp."""
    return dt.datetime.now(dt.UTC)


# pylint: disable-next=too-many-arguments  # Independent failure-reporting inputs.
async def record_launch_failure(  # ruff: ignore[too-many-arguments]  # Independent failure-reporting inputs.
    uow_factory: UnitOfWorkFactory,
    run_id: uuid.UUID,
    *,
    error_message: str,
    error_category: str,
    clock: Clock = _utc_now,
) -> None:
    """Mark a run failed for a scheduling failure, ignoring terminal runs.

    Parameters
    ----------
    uow_factory
        Callable producing the recording transaction.
    run_id
        Persisted run whose scheduling failed.
    error_message
        Failure detail retained on the run.
    error_category
        Stable failure classification such as ``launcher.overloaded``.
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
                    error_message=error_message,
                    error_category=error_category,
                ),
            )
        except RunAlreadyTerminal, RunNotFound:
            await uow.rollback()
        else:
            await uow.commit()


async def launch_pending_run(
    uow_factory: UnitOfWorkFactory,
    run: GenerationRun,
    *,
    launcher: GenerationRunLauncher,
    clock: Clock = _utc_now,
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
        await record_launch_failure(
            uow_factory,
            run.id,
            error_message=str(exc),
            error_category="launcher.overloaded",
            clock=clock,
        )
        raise
    except Exception as exc:
        await record_launch_failure(
            uow_factory,
            run.id,
            error_message=str(exc),
            error_category="launcher.scheduling",
            clock=clock,
        )
        raise

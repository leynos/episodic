"""Real-PostgreSQL check: cancellation during failed draft preservation.

py-pglite serves one connection, so shutdown cancelling a task that is paused
after its failed draft append cannot interleave with a sweep there. This test
runs only when ``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL
server.
"""

import asyncio
import dataclasses as dc
import functools
import typing as typ

import pytest
import sqlalchemy as sa

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.storage.usage_spool import SqlAlchemyGenerationUsageSpool
from episodic.canonical.storage.workflow_checkpoint_models import (
    WorkflowCheckpointRecord,
)
from episodic.generation.launcher_scheduling import (
    DEFAULT_CANCELLATION_WRITE_TIMEOUT_SECONDS,
)
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_lifecycle_race as lifecycle_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.generation_run_launcher_draft_gate_support import (
    DraftWriteGate,
    FaultingUnitOfWork,
)
from tests.generation_run_launcher_support import (
    RecordingDraftGenerator,
    draft_result,
    launcher,
    prepare_pending_run,
    valid_tei,
)

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.generation.launcher import InProcessGenerationRunLauncher

__all__ = ["postgres_factory"]

_TIMEOUT_SECONDS = 20.0


async def _is_spooled(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> bool:
    """Return whether *run_id* has exactly one spool row."""
    async with factory() as session:
        count = await session.scalar(
            sa
            .select(sa.func.count())
            .select_from(WorkflowCheckpointRecord)
            .where(
                WorkflowCheckpointRecord.workflow_id == str(run_id),
                WorkflowCheckpointRecord.workflow_type == "generation_run_draft_usage",
            )
        )
    return count == 1


def _faulting_launcher(
    factory: async_sessionmaker[AsyncSession],
    fault: failed_race._PreservationFault,
    gate: DraftWriteGate,
) -> InProcessGenerationRunLauncher:
    """Build a launcher whose draft append and preservation lock fail."""
    return dc.replace(
        launcher(factory, RecordingDraftGenerator(draft_result(valid_tei()))),
        uow_factory=lambda: FaultingUnitOfWork(factory, fault, gate),
        cost_recorder_factory=lifecycle_race._cost_recorder_factory(),
        usage_hold_session_factory=factory,
        usage_spool=SqlAlchemyGenerationUsageSpool(factory),
    )


@pytest.mark.asyncio
async def test_shutdown_cancellation_keeps_the_retained_draft(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Shutdown mid-preservation keeps the draft and never terminalizes bare."""
    factory = postgres_factory
    run_id, _ = await prepare_pending_run(factory)
    fault = failed_race._PreservationFault()
    gate = DraftWriteGate(fail=True, pause_after_rollback=True)
    run_launcher = _faulting_launcher(factory, fault, gate)

    await lifecycle_race._pause_after_rollback(run_id, run_launcher, gate)
    # Shutdown cancels the paused task: the executor retains the draft before
    # the scheduler's fallback cancellation write would run.
    shutdown = asyncio.create_task(run_launcher.shutdown())
    await failed_race._wait_for(
        functools.partial(_is_spooled, factory, run_id),
        description="the cancelled draft was spooled",
    )
    assert not shutdown.done(), "shutdown waits for the paused task to exit"
    gate.rollback_ready.set()
    await asyncio.wait_for(
        shutdown,
        _TIMEOUT_SECONDS + DEFAULT_CANCELLATION_WRITE_TIMEOUT_SECONDS,
    )
    status, kinds = await lifecycle_race._load(factory, run_id)
    assert status is GenerationRunStatus.RUNNING, (status, kinds)
    assert kinds == ["run.started"], (status, kinds)
    # The fault stays live through shutdown; the retained draft is costed
    # from the spool when a sweep later reclaims the run.
    report = await asyncio.wait_for(
        failed_race._recovery(factory).sweep(), _TIMEOUT_SECONDS
    )
    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report
    await failed_race._assert_costed_failed_run(factory, run_id)

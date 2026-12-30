"""Pre-graph execution deadline tests for the generation-run launcher.

Hold acquisition and the quality-mode read share one absolute deadline with
the content-generation graph: a blocked read times out and records a deadline
failure, and a delayed read shortens the graph's remaining window.
"""

import asyncio
import dataclasses as dc
import typing as typ

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.generation.launcher_deadline import LeaseSettings
from tests.generation_run_launcher_observation_support import RecordingMetrics
from tests.generation_run_launcher_read_fault_support import (
    RunReadFaultUnitOfWork,
    blocking_read_fault,
    delayed_read_fault,
)
from tests.generation_run_launcher_support import (
    LauncherOptions,
    draft_result,
    launcher,
    prepare_pending_run,
    valid_tei,
)

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.generation.draft_script import (
        DraftScriptGenerator,
        DraftScriptRequest,
        DraftScriptResult,
    )
    from episodic.generation.launcher import InProcessGenerationRunLauncher

_METRIC_EXECUTION_TIMEOUTS = "generation_run_execution_timeouts_total"


@dc.dataclass(slots=True)
class _DelayedDraftGenerator:
    """Draft generator that sleeps *delay* seconds before returning a draft."""

    delay: float

    async def generate(self, request: DraftScriptRequest) -> DraftScriptResult:
        """Wait, then return a valid draft."""
        _ = request
        await asyncio.sleep(self.delay)
        return draft_result(valid_tei())


def _faulted_launcher(
    session_factory: async_sessionmaker[AsyncSession],
    fault: object,
    *,
    lease: LeaseSettings,
    metrics: RecordingMetrics,
) -> InProcessGenerationRunLauncher:
    """Build a launcher whose quality-mode read carries *fault*."""
    generator = typ.cast("DraftScriptGenerator", _DelayedDraftGenerator(0.3))
    return dc.replace(
        launcher(
            session_factory,
            generator,
            options=LauncherOptions(),
        ),
        uow_factory=lambda: RunReadFaultUnitOfWork(
            session_factory,
            typ.cast("typ.Any", fault),
        ),
        lease=lease,
        metrics=metrics,
    )


async def _load_state(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> tuple[GenerationRunStatus, str | None, list[str]]:
    """Return one run's status, error category and event kinds."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        run = await uow.generation_runs.get_run(run_id)
        events = await uow.generation_runs.list_events(run_id)
    assert run is not None, f"run {run_id} was not persisted"
    return run.status, run.error_category, [event.kind for event in events]


def _timeout_causes(metrics: RecordingMetrics) -> list[dict[str, str]]:
    """Return the labels of recorded execution-timeout observations."""
    return [
        observation.labels
        for observation in metrics.observations
        if observation.name == _METRIC_EXECUTION_TIMEOUTS
    ]


@pytest.mark.asyncio
async def test_blocked_pre_claim_read_fails_with_the_execution_deadline(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A quality-mode read blocked past the deadline fails the pending run."""
    run_id, _ = await prepare_pending_run(session_factory)
    fault = blocking_read_fault()
    metrics = RecordingMetrics()
    run_launcher = _faulted_launcher(
        session_factory,
        fault,
        lease=LeaseSettings(lease_seconds=0.6, margin_seconds=0.4),
        metrics=metrics,
    )
    try:
        await run_launcher.launch(run_id)
        await asyncio.wait_for(fault.started.wait(), timeout=5)
        await asyncio.wait_for(run_launcher.drain(), timeout=5)
    finally:
        fault.release.set()
    status, category, kinds = await _load_state(session_factory, run_id)
    assert status is GenerationRunStatus.FAILED, (status, kinds)
    assert category == "launcher.execution_timeout", category
    assert kinds.count("run.failed") == 1, kinds
    assert {"cause": "deadline"} in _timeout_causes(metrics), metrics.observations


@pytest.mark.asyncio
async def test_delayed_read_shortens_the_graphs_remaining_deadline(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A slow read plus graph work past one window times out the run."""
    run_id, _ = await prepare_pending_run(session_factory)
    metrics = RecordingMetrics()
    run_launcher = _faulted_launcher(
        session_factory,
        delayed_read_fault(0.3),
        lease=LeaseSettings(lease_seconds=0.5, margin_seconds=0.1),
        metrics=metrics,
    )
    started = asyncio.get_running_loop().time()
    await run_launcher.launch(run_id)
    await asyncio.wait_for(run_launcher.drain(), timeout=5)
    elapsed = asyncio.get_running_loop().time() - started
    status, category, kinds = await _load_state(session_factory, run_id)
    assert status is GenerationRunStatus.FAILED, (status, kinds)
    assert category == "launcher.execution_timeout", category
    assert kinds.count("run.failed") == 1, kinds
    assert elapsed < 1.0, f"the absolute deadline did not bound the run: {elapsed:.2f}s"
    assert {"cause": "deadline"} in _timeout_causes(metrics), metrics.observations

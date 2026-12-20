"""Execution deadline tests for the generation-run launcher."""

import asyncio
import dataclasses as dc
import typing as typ

import pytest

from episodic.canonical.domain import GenerationRun, GenerationRunStatus
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.generation.launcher_deadline import (
    GenerationExecutionTimeoutError,
    LeaseSettings,
    run_within_lease,
)
from episodic.llm.ports import LLMDeadlineExceededError
from tests.generation_run_launcher_observation_support import RecordingMetrics
from tests.generation_run_launcher_support import (
    BlockingDraftGenerator,
    LauncherOptions,
    launcher,
    prepare_pending_run,
)

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.generation.launcher import InProcessGenerationRunLauncher

_METRIC_EXECUTION_TIMEOUTS = "generation_run_execution_timeouts_total"


class _SlowDraftGenerator:
    """Draft generator that sleeps past the execution deadline."""

    def __init__(self, delay: float) -> None:
        """Store how long generation should sleep."""
        self._delay = delay

    async def generate(self, request: object) -> object:
        """Sleep longer than the run's execution deadline."""
        _ = request
        await asyncio.sleep(self._delay)
        msg = "generation should have been cancelled by the deadline"
        raise AssertionError(msg)


class _RefusingDraftGenerator:
    """Draft generator whose provider attempt is refused at the deadline."""

    async def generate(self, request: object) -> object:
        """Raise the provider start refusal raised by the adapter."""
        _ = request
        msg = "provider attempt cannot finish in time"
        raise LLMDeadlineExceededError(msg)


class _InnerTimeoutGenerator:
    """Draft generator that raises its own TimeoutError."""

    async def generate(self, request: object) -> object:
        """Raise an unrelated TimeoutError from inside the work."""
        _ = request
        msg = "inner timeout"
        raise TimeoutError(msg)


async def _load_state(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> tuple[GenerationRun, list[str]]:
    """Load a run and its event kinds."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        run = await uow.generation_runs.get_run(run_id)
        events = await uow.generation_runs.list_events(run_id)
    assert run is not None, f"run {run_id} was not persisted"
    return run, [event.kind for event in events]


def _build_launcher(
    session_factory: async_sessionmaker[AsyncSession],
    generator: object,
    *,
    settings: LeaseSettings | None = None,
    metrics: RecordingMetrics | None = None,
) -> InProcessGenerationRunLauncher:
    """Build a no-QA launcher over the supplied generator and lease."""
    run_launcher = launcher(
        session_factory,
        typ.cast("typ.Any", generator),
        options=LauncherOptions(),
    )
    overrides: dict[str, object] = {}
    if settings is not None:
        overrides["lease"] = settings
    if metrics is not None:
        overrides["metrics"] = metrics
    return dc.replace(run_launcher, **overrides)


async def _run_to_failure(
    session_factory: async_sessionmaker[AsyncSession],
    generator: object,
    *,
    settings: LeaseSettings | None = None,
    metrics: RecordingMetrics | None = None,
) -> tuple[GenerationRun, list[str]]:
    """Launch one run to terminal failure and return its persisted state."""
    run_id, _ = await prepare_pending_run(session_factory)
    run_launcher = _build_launcher(
        session_factory,
        generator,
        settings=settings,
        metrics=metrics,
    )
    await run_launcher.launch(run_id)
    await run_launcher.drain()
    return await _load_state(session_factory, run_id)


async def _launch_blocking(
    session_factory: async_sessionmaker[AsyncSession],
    generator: BlockingDraftGenerator,
    *,
    settings: LeaseSettings,
) -> tuple[uuid.UUID, InProcessGenerationRunLauncher]:
    """Launch a blocking generator and return its run id and launcher."""
    run_id, _ = await prepare_pending_run(session_factory)
    run_launcher = _build_launcher(session_factory, generator, settings=settings)
    await run_launcher.launch(run_id)
    return run_id, run_launcher


def test_lease_settings_rejects_invalid_windows() -> None:
    """Margins must be positive and strictly shorter than the lease."""
    with pytest.raises(ValueError, match="margin_seconds must be positive"):
        LeaseSettings(lease_seconds=60, margin_seconds=0)
    with pytest.raises(ValueError, match="margin_seconds must be less than"):
        LeaseSettings(lease_seconds=60, margin_seconds=60)
    with pytest.raises(ValueError, match="finite"):
        LeaseSettings(lease_seconds=float("inf"), margin_seconds=10)


def test_lease_settings_execution_window_excludes_margin() -> None:
    """Execution time is the lease length minus the margin."""
    settings = LeaseSettings(lease_seconds=900, margin_seconds=60)
    assert settings.execution_seconds == 840, settings


@pytest.mark.asyncio
async def test_run_within_lease_returns_finished_work() -> None:
    """Work that finishes inside the deadline returns its value."""

    async def work() -> str:
        """Return immediately after yielding to the loop."""
        await asyncio.sleep(0)
        return "done"

    result = await run_within_lease(work(), LeaseSettings(1.0, 0.5))
    assert result == "done", result


@pytest.mark.asyncio
async def test_run_within_lease_converts_an_expired_scope() -> None:
    """The enclosing scope's expiry becomes GenerationExecutionTimeoutError."""
    settings = LeaseSettings(lease_seconds=0.05, margin_seconds=0.025)

    async def work() -> None:
        """Wait past the deadline."""
        await asyncio.sleep(1.0)

    with pytest.raises(GenerationExecutionTimeoutError, match="execution deadline"):
        await run_within_lease(work(), settings)


@pytest.mark.asyncio
async def test_run_within_lease_preserves_inner_timeout() -> None:
    """A TimeoutError raised by the work itself is not the lease deadline."""
    settings = LeaseSettings(lease_seconds=5.0, margin_seconds=1.0)

    async def work() -> None:
        """Raise the work's own TimeoutError after yielding."""
        await asyncio.sleep(0)
        msg = "inner timeout"
        raise TimeoutError(msg)

    with pytest.raises(TimeoutError, match="inner timeout") as exc_info:
        await run_within_lease(work(), settings)
    assert not isinstance(exc_info.value, GenerationExecutionTimeoutError), (
        exc_info.value
    )


@pytest.mark.asyncio
async def test_run_within_lease_passes_external_cancellation_through() -> None:
    """Cancelling the enclosing task is not reclassified as a deadline."""
    settings = LeaseSettings(lease_seconds=5.0, margin_seconds=1.0)
    started = asyncio.Event()

    async def work() -> None:
        """Signal readiness and wait to be cancelled."""
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(run_within_lease(work(), settings))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def _assert_failed_once(run: GenerationRun, kinds: list[str]) -> None:
    """Assert one terminal failure was recorded with one failure event."""
    assert run.status is GenerationRunStatus.FAILED, run.status
    assert kinds.count("run.failed") == 1, kinds


_LAUNCH_FAILURE_CASES = (
    pytest.param(
        _SlowDraftGenerator(5.0),
        LeaseSettings(lease_seconds=0.6, margin_seconds=0.4),
        "deadline",
        id="launcher-deadline",
    ),
    pytest.param(
        _RefusingDraftGenerator(),
        None,
        "provider_start_refused",
        id="provider-start-refusal",
    ),
)

_CANCELLATION_CASES = (
    pytest.param(
        LeaseSettings(lease_seconds=10.0, margin_seconds=1.0),
        None,
        frozenset({"launcher.shutdown"}),
        id="shutdown-before-deadline",
    ),
    pytest.param(
        LeaseSettings(lease_seconds=0.2, margin_seconds=0.1),
        0.1,
        frozenset({"launcher.execution_timeout", "launcher.shutdown"}),
        id="deadline-shutdown-race",
    ),
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("generator", "settings", "expected_cause"),
    _LAUNCH_FAILURE_CASES,
)
async def test_launcher_deadline_and_refusal_record_their_cause(
    session_factory: async_sessionmaker[AsyncSession],
    generator: object,
    settings: LeaseSettings | None,
    expected_cause: str,
) -> None:
    """Deadline and provider refusal fail the run with distinct metric causes."""
    metrics = RecordingMetrics()
    run, kinds = await _run_to_failure(
        session_factory,
        generator,
        settings=settings,
        metrics=metrics,
    )

    _assert_failed_once(run, kinds)
    assert run.error_category == "launcher.execution_timeout", (
        run.error_category,
        run.error_message,
    )
    timeout_observations = [
        observation
        for observation in metrics.observations
        if observation.name == _METRIC_EXECUTION_TIMEOUTS
    ]
    assert timeout_observations, metrics.observations
    assert timeout_observations[-1].labels == {"cause": expected_cause}, (
        timeout_observations[-1].labels
    )


@pytest.mark.asyncio
async def test_launcher_does_not_reclassify_inner_timeout(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A TimeoutError raised by the generator stays unexpected."""
    run_id, _ = await prepare_pending_run(session_factory)
    run_launcher = _build_launcher(session_factory, _InnerTimeoutGenerator())

    await run_launcher.launch(run_id)
    await run_launcher.drain()

    run, _ = await _load_state(session_factory, run_id)
    assert run.status is GenerationRunStatus.FAILED, run.status
    assert run.error_category == "unexpected", run.error_category


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("settings", "sleep_seconds", "expected_categories"),
    _CANCELLATION_CASES,
)
async def test_shutdown_cancellation_and_deadline_race_terminate_once(
    session_factory: async_sessionmaker[AsyncSession],
    settings: LeaseSettings,
    sleep_seconds: float | None,
    expected_categories: frozenset[str],
) -> None:
    """Shutdown cancellation and a racing deadline leave one failure."""
    generator = BlockingDraftGenerator()
    run_id, run_launcher = await _launch_blocking(
        session_factory,
        generator,
        settings=settings,
    )

    await asyncio.wait_for(generator.started.wait(), timeout=30)
    if sleep_seconds is not None:
        await asyncio.sleep(sleep_seconds)
    await run_launcher.shutdown()

    run, kinds = await _load_state(session_factory, run_id)
    _assert_failed_once(run, kinds)
    assert run.error_category in expected_categories, run.error_category

"""Real-PostgreSQL check: shutdown bounds a stalled hold-release commit.

py-pglite serves one connection, so a sweep cannot run beside a stalled hold
commit there. This test runs only when ``EPISODIC_TEST_POSTGRES_DSN`` names a
disposable PostgreSQL server.
"""

import asyncio
import dataclasses as dc
import typing as typ

import pytest

from episodic.generation import usage_hold_registry as registry_module
from episodic.generation.usage_hold import shared_holds
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._usage_hold_gate_support import (
    GatedHoldSessionFactory,
    HoldSessionGate,
)
from tests.generation_run_launcher_support import prepare_pending_run

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.generation.launcher import InProcessGenerationRunLauncher
    from episodic.generation.usage_hold import RunUsageHolds
    from tests.generation_run_launcher_draft_gate_support import DraftWriteGate

__all__ = ["postgres_factory"]

_TIMEOUT_SECONDS = 20.0
_RELEASE_TIMEOUT_MESSAGE = "generation_run_launcher.usage_hold_release_timeout"


def _record_messages(logged: list[str]) -> cabc.Callable[..., None]:
    """Return a log_info replacement appending message templates."""

    def record_log(_logger: object, message: str, *args: object) -> None:
        """Capture the log message template."""
        del args
        logged.append(message)

    return record_log


@dc.dataclass(slots=True)
class _StalledHoldSetup:
    """A launcher whose failed draft is retained and whose hold commit stalls."""

    factory: async_sessionmaker[AsyncSession]
    run_launcher: InProcessGenerationRunLauncher
    gate: DraftWriteGate
    hold_gate: HoldSessionGate
    holds: RunUsageHolds


def _stall_setup(
    factory: async_sessionmaker[AsyncSession],
) -> _StalledHoldSetup:
    """Build the launcher whose retained draft is faulted and hold commit gated."""
    fault = failed_race._PreservationFault()
    base_launcher, gate = failed_race._launcher(factory, fault)
    hold_gate = HoldSessionGate(stall_commit=True)
    gated = typ.cast(
        "async_sessionmaker[AsyncSession]",
        GatedHoldSessionFactory(factory, hold_gate),
    )
    run_launcher = dc.replace(
        base_launcher,
        usage_hold_session_factory=gated,
        # Long enough for the retained-draft close to finish its attempts,
        # short enough that the stalled hold commit's wait is visibly bounded.
        cancellation_write_timeout_seconds=2.0,
    )
    return _StalledHoldSetup(
        factory,
        run_launcher,
        gate,
        hold_gate,
        shared_holds(gated),
    )


async def _retain_draft(
    setup: _StalledHoldSetup,
    run_id: uuid.UUID,
) -> None:
    """Run to exhausted preservation with its hold still open."""
    await setup.run_launcher.launch(run_id)
    await asyncio.wait_for(
        setup.gate.started.wait(),
        failed_race._TIMEOUT_SECONDS,
    )
    setup.gate.release.set()
    await asyncio.wait_for(
        setup.run_launcher.drain(),
        failed_race._TIMEOUT_SECONDS,
    )
    assert setup.holds.is_held(run_id), "the retained draft must keep the hold"


async def _assert_stalled_hold_blocks_sweep(
    setup: _StalledHoldSetup,
    run_id: uuid.UUID,
    logged: list[str],
    elapsed: float,
) -> None:
    """Assert shutdown returned bounded while the stalled commit kept the row."""
    assert elapsed < 10.0, f"shutdown outran its deadline: {elapsed:.2f}s"
    assert setup.hold_gate.commit_started.is_set(), "shutdown reached the commit"
    assert any(message.startswith(_RELEASE_TIMEOUT_MESSAGE) for message in logged), (
        logged
    )
    assert not setup.holds.is_held(run_id), "ownership dropped while commit stalls"
    report = await asyncio.wait_for(
        failed_race._recovery(setup.factory).sweep(),
        failed_race._TIMEOUT_SECONDS,
    )
    assert report.reclaimed == 0, "the stalled commit still protects the row"


@pytest.mark.asyncio
async def test_shutdown_bounds_a_stalled_hold_release_commit(
    postgres_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled hold commit leaves shutdown bounded and the row protected."""
    setup = _stall_setup(postgres_factory)
    run_id, _ = await prepare_pending_run(setup.factory)
    logged: list[str] = []
    monkeypatch.setattr(registry_module, "log_info", _record_messages(logged))
    try:
        await _retain_draft(setup, run_id)
        loop = asyncio.get_running_loop()
        started = loop.time()
        await asyncio.wait_for(setup.run_launcher.shutdown(), _TIMEOUT_SECONDS)
        await _assert_stalled_hold_blocks_sweep(
            setup,
            run_id,
            logged,
            loop.time() - started,
        )
    finally:
        setup.hold_gate.commit_release.set()
        await asyncio.wait_for(setup.holds.drain(), _TIMEOUT_SECONDS)
    assert not setup.holds.is_held(run_id), "the release committed cleanly"
    report = await asyncio.wait_for(
        failed_race._recovery(setup.factory).sweep(),
        failed_race._TIMEOUT_SECONDS,
    )
    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report
    await failed_race._assert_costed_failed_run(setup.factory, run_id)

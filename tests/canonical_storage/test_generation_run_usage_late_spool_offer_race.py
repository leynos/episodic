"""Real-PostgreSQL race: a late spool offer cannot block a successful run.

py-pglite serves one connection, so the writer, the paused spool offer, and
the success transition cannot interleave there. This test runs only when
``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL server.

A refused re-arm starts a detached spool offer that pauses before inserting
its row. Snapshot resolution then returns no snapshot, so no refreshed hand-off
is awaited, and the draft event commits. The writer must drain the paused
offer and resolve the row it inserts before the success transition checks for
suspended spool rows; releasing the offer only after the event commits must
still leave the run succeeding with its spool row resolved.
"""

import asyncio
import contextlib
import dataclasses as dc
import functools
import typing as typ

import pytest

from episodic.canonical.domain import (
    GenerationRunStatus,
    WorkflowCheckpointStatus,
)
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage import (
    test_generation_run_recovery_pricing_pin as pricing_pin_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_spool_snapshot_race as snapshot_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._spool_handoff_race_support import (
    _TIMEOUT_SECONDS,
    _all_spool_rows,
    _handoff_case,
    _handoff_rows,
    _HandoffCase,
    _UowBuilder,
    _usage_rows,
)
from tests.generation_run_launcher_draft_gate_support import (
    DraftWriteGate,
    FaultingUnitOfWork,
)

if typ.TYPE_CHECKING:
    import datetime as dt
    import pathlib
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.domain import EpisodeTeiUpdate
    from episodic.canonical.storage import SqlAlchemyUnitOfWork
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.cost.ports import BillingPeriodKey, CostLedgerEntryId
    from episodic.cost.recorder import CostProviderOperation, ProviderCallRecord
    from episodic.cost.recorder_types import (
        CostRecorderPort,
        ResolvedProviderPricing,
    )

__all__ = ["postgres_factory"]

#: Grace for the success transition to start before the offer is released.
#: The fixed writer blocks in its offer drain until release, so only an
#: uncoordinated writer reaches the transition while the offer is still paused.
_SUCCESS_OBSERVATION_SECONDS = 1.0


@dc.dataclass(slots=True)
class _SuccessGate:
    """Pause the first successful episode update before the terminal write."""

    entered: asyncio.Event = dc.field(default_factory=asyncio.Event)
    release: asyncio.Event = dc.field(default_factory=asyncio.Event)


class _GatedEpisodes:
    """Episode repository proxy that pauses its first update for the test."""

    def __init__(self, inner: object, gate: _SuccessGate) -> None:
        """Wrap *inner* and bind the gate paused on its first update."""
        self._inner = typ.cast("typ.Any", inner)
        self._gate = gate

    def __getattr__(self, name: str) -> object:
        """Delegate every other repository attribute to the inner store."""
        return getattr(self._inner, name)

    async def update(
        self,
        episode_id: uuid.UUID,
        *,
        update: EpisodeTeiUpdate,
    ) -> object:
        """Pause the first episode update, then delegate it."""
        if not self._gate.entered.is_set():
            self._gate.entered.set()
            await self._gate.release.wait()
        return await self._inner.update(episode_id, update=update)


class _SuccessGatedUnitOfWork(FaultingUnitOfWork):
    """Faulting unit of work whose episode update pauses once."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        fault: failed_race._PreservationFault,
        gate: DraftWriteGate,
        success_gate: _SuccessGate,
    ) -> None:
        """Open the faulting unit of work with a success-transition gate."""
        super().__init__(session_factory, fault, gate)
        self._success_gate = success_gate

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        """Open the unit of work and gate its episode updates."""
        uow = await super().__aenter__()
        uow.episodes = typ.cast(
            "typ.Any",
            _GatedEpisodes(uow.episodes, self._success_gate),
        )
        return uow


def _success_uow_builder(
    factory: async_sessionmaker[AsyncSession],
    success_gate: _SuccessGate,
) -> _UowBuilder:
    """Return a unit-of-work builder whose episode update pauses once."""

    def build(
        fault: failed_race._PreservationFault,
        gate: DraftWriteGate,
    ) -> CanonicalUnitOfWork:
        """Build a unit of work whose episode update pauses at the gate."""
        return _SuccessGatedUnitOfWork(factory, fault, gate, success_gate)

    return build


class _NoSnapshotRecorder:
    """Recorder that pauses resolution, then reports no matching snapshot."""

    def __init__(
        self,
        inner: CostRecorderPort,
        entered: asyncio.Event,
        release: asyncio.Event,
    ) -> None:
        """Wrap *inner* and pause its first resolution on *release*."""
        self._inner = inner
        self._entered = entered
        self._release = release

    async def resolve_pricing_snapshot(
        self,
        provider: CostProviderOperation,
        *,
        at: dt.datetime | None = None,
    ) -> ResolvedProviderPricing:
        """Pause resolution, then report that no snapshot matches the draft."""
        _ = (provider, at)
        self._entered.set()
        await self._release.wait()
        msg = "no pricing snapshot matches"
        raise LookupError(msg)

    async def pin_run_pricing(
        self,
        workflow_run_id: str,
        providers: tuple[CostProviderOperation, ...],
        billing_period_key: BillingPeriodKey,
        *,
        at: dt.datetime | None = None,
    ) -> None:
        """Delegate pricing pins to the wrapped recorder."""
        await self._inner.pin_run_pricing(
            workflow_run_id, providers, billing_period_key, at=at
        )

    async def record_provider_call(
        self,
        record: ProviderCallRecord,
    ) -> CostLedgerEntryId:
        """Delegate provider-call recording to the wrapped recorder."""
        return await self._inner.record_provider_call(record)

    async def finalize_run(
        self,
        workflow_run_id: str,
        workflow_node: str | None,
        *,
        recorded_at: dt.datetime | None = None,
    ) -> CostLedgerEntryId:
        """Delegate roll-up recording to the wrapped recorder."""
        return await self._inner.finalize_run(
            workflow_run_id,
            workflow_node,
            recorded_at=recorded_at,
        )


async def _draft_event_committed(case: _HandoffCase) -> bool:
    """Report whether *case*'s draft event has committed."""
    return await failed_race._draft_event_count(case.factory, case.run_id) == 1


async def _usage_row_exists(case: _HandoffCase) -> bool:
    """Report whether *case* has a committed draft-usage spool row."""
    return bool(await _usage_rows(case.factory, case.run_id))


async def _paused_offer_before_event(
    case: _HandoffCase, entered: asyncio.Event
) -> None:
    """Drive snapshot resolution and a refused re-arm to a paused offer."""
    # The wrapped resolution drives its own gate; let the inner pin resolve
    # the catalogue immediately.
    case.catalogue.release.set()
    case.spool.pause_provisional = True
    await asyncio.wait_for(entered.wait(), _TIMEOUT_SECONDS)
    case.refusing.armed = True
    await asyncio.wait_for(case.refusing.failed.wait(), _TIMEOUT_SECONDS)
    await asyncio.wait_for(case.spool.provisional_stalled.wait(), _TIMEOUT_SECONDS)
    assert await _all_spool_rows(case.factory, case.run_id) == [], (
        "the paused offer must not have inserted its spool row yet"
    )


async def _release_success(case: _HandoffCase, success_gate: _SuccessGate) -> None:
    """Release the success gate and assert the run's ledger and pricing pin."""
    success_gate.release.set()
    await asyncio.wait_for(case.run_launcher.drain(), _TIMEOUT_SECONDS)
    status, kinds = await failed_race._load(case.factory, case.run_id)
    assert status is GenerationRunStatus.SUCCEEDED, (status, kinds)
    assert "draft.generated" in kinds, kinds
    assert "run.succeeded" in kinds, kinds
    assert "run.failed" not in kinds, kinds
    ledger = await pricing_pin_race._ledger_rows(case.factory, case.run_id)
    assert [row.scope for row in ledger] == ["provider_call", "task"], ledger
    assert ledger[0].computed_cost_minor == 300, ledger[0]
    assert ledger[0].recorded_at == snapshot_race._EVENT_INSTANT, ledger[0]
    assert ledger[0].billing_period_key == "2026-06", ledger[0]
    pins = await pricing_pin_race._pin_rows(case.factory, case.run_id)
    assert len(pins) == 1, pins
    assert pins[0].billing_period_key == "2026-06", pins[0]


@pytest.mark.asyncio
async def test_committed_event_drains_a_paused_offer_before_success(
    postgres_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """A late offer cannot leave a suspended row at the success transition."""
    entered = asyncio.Event()
    release_resolution = asyncio.Event()
    success_gate = _SuccessGate()

    def wrap(recorder: CostRecorderPort) -> CostRecorderPort:
        """Wrap one built recorder so its snapshot resolution is gated."""
        return typ.cast(
            "CostRecorderPort",
            _NoSnapshotRecorder(recorder, entered, release_resolution),
        )

    case = await _handoff_case(
        postgres_factory,
        tmp_path,
        wrap_recorder=wrap,
        uow_builder=_success_uow_builder(postgres_factory, success_gate),
    )
    try:
        await _paused_offer_before_event(case, entered)
        case.fault.active = False
        case.gate.fail = False
        release_resolution.set()
        await asyncio.wait_for(case.gate.started.wait(), _TIMEOUT_SECONDS)
        case.gate.release.set()
        await failed_race._wait_for(
            functools.partial(_draft_event_committed, case),
            description="the draft event commits while the offer stays paused",
        )
        assert await _handoff_rows(case.factory, case.run_id) == [], (
            "no snapshot was selected, so no hand-off row may exist"
        )

        # A coordinated writer cannot reach the success transition until the
        # paused offer drains; release the offer once that ordering is clear.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                success_gate.entered.wait(), _SUCCESS_OBSERVATION_SECONDS
            )
        case.spool.release_provisional.set()
        await failed_race._wait_for(
            functools.partial(_usage_row_exists, case),
            description="the released offer inserts its provisional spool row",
        )
        await asyncio.wait_for(success_gate.entered.wait(), _TIMEOUT_SECONDS)
        rows = await _all_spool_rows(case.factory, case.run_id)
        assert rows, "the provisional offer must have inserted its row"
        assert all(status is WorkflowCheckpointStatus.RESUMED for status, _ in rows), (
            "a suspended spool row must not reach the success transition"
        )

        await _release_success(case, success_gate)
    finally:
        case.catalogue.release.set()
        release_resolution.set()
        case.spool.release_provisional.set()
        success_gate.release.set()
        case.gate.release.set()
        case.fault.active = False
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)

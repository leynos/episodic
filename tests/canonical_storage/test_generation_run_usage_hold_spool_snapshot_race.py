"""Real-PostgreSQL race: the spooled draft keeps selected pricing and instant.

py-pglite serves one connection, so a stalled spool save and the writer's
snapshot selection cannot interleave there. These tests run only when
``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL server.

A hold re-arm is refused while the writer selects its pricing snapshot. The
refused guard offers a provisional, snapshot-less draft whose capture instant
falls in the May billing period, while the writer's selected snapshot belongs
to June. The test pauses that first save, lets a later save commit it, and
waits for the refreshed offer to store the June snapshot. Releasing the older
save must not downgrade the row. Interrupting the event write then leaves only
the spooled snapshot, so after the June card changes a recovery sweep must
replay the selected snapshot and its June event instant instead of resolving
the changed catalogue at the old May instant.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import functools
import typing as typ

import pytest

from episodic.canonical.domain import (
    GenerationRunStatus,
    WorkflowCheckpointStatus,
)
from episodic.canonical.storage.usage_spool import SqlAlchemyGenerationUsageSpool
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.generation.launcher_deadline import LeaseSettings
from episodic.generation.usage_hold import shared_holds
from tests.canonical_storage import (
    test_generation_run_recovery_cost_instants as cost_instants,
)
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage import (
    test_generation_run_recovery_pricing_pin as pricing_pin_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_initial_preservation_race as initial_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_retention_race as retention_race,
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
    import pathlib
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.generation_usage_spool_ports import (
        GenerationUsageSpoolPort,
        UsageSpoolRecord,
    )
    from episodic.cost.pricing_snapshot import PricingSnapshot, PricingSubject
    from episodic.generation.launcher import InProcessGenerationRunLauncher

__all__ = ["postgres_factory"]

_MAY_CARD = dt.datetime(2026, 5, 1, tzinfo=dt.UTC)
_JUNE_CARD = dt.datetime(2026, 6, 1, tzinfo=dt.UTC)
_PROVISIONAL = dt.datetime(2026, 5, 31, 23, 30, tzinfo=dt.UTC)
_EVENT_INSTANT = dt.datetime(2026, 6, 1, 0, 30, tzinfo=dt.UTC)
_LATER_INSTANT = dt.datetime(2026, 7, 1, tzinfo=dt.UTC)
_TIMEOUT_SECONDS = 20.0


class _BillingClock:
    """Clock returning May for claim and provisional draft, June for the event."""

    def __init__(self) -> None:
        """Start before any clock reading."""
        self.calls = 0

    def __call__(self) -> dt.datetime:
        """Advance across the billing-period boundary once."""
        self.calls += 1
        if self.calls <= 2:
            return _PROVISIONAL
        if self.calls == 3:
            return _EVENT_INSTANT
        return _LATER_INSTANT


class _GatedCatalogue(FilePricingCatalogue):
    """Catalogue whose first resolution waits for the test."""

    def __init__(self, directory: pathlib.Path) -> None:
        """Load the directory's cards and start ungated."""
        super().__init__(directory)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self._gated = False

    async def resolve(
        self,
        subject: PricingSubject,
        *,
        at: dt.datetime | None = None,
    ) -> PricingSnapshot:
        """Pause the first resolution until the test releases it."""
        if not self._gated:
            self._gated = True
            self.entered.set()
            await self.release.wait()
        return await super().resolve(subject, at=at)


class _StallingSpool:
    """Spool double that pauses its first save until the test releases it."""

    def __init__(self, inner: GenerationUsageSpoolPort) -> None:
        """Wrap the real SQL spool and start with no saves."""
        self._inner = inner
        self.saves = 0
        self.first: UsageSpoolRecord | None = None
        self.stalled = asyncio.Event()
        self.release = asyncio.Event()
        self.first_done = asyncio.Event()

    async def save(self, record: UsageSpoolRecord) -> None:
        """Pause the first save, delegating the rest immediately."""
        self.saves += 1
        position = self.saves
        if position == 1:
            self.first = record
            self.stalled.set()
            await self.release.wait()
        await self._inner.save(record)
        if position == 1:
            self.first_done.set()

    async def save_handoff(self, record: UsageSpoolRecord) -> None:
        """Delegate the pricing hand-off save to the wrapped spool."""
        await self._inner.save_handoff(record)

    async def resolve(self, run_id: uuid.UUID, provider_response_id: str) -> None:
        """Delegate resolution to the wrapped spool."""
        await self._inner.resolve(run_id, provider_response_id)

    async def is_spooled(
        self,
        run_id: uuid.UUID,
        provider_response_id: str,
        *,
        expected: UsageSpoolRecord | None = None,
    ) -> bool:
        """Delegate the committed-row check to the wrapped spool."""
        return await self._inner.is_spooled(
            run_id, provider_response_id, expected=expected
        )


def _snapshot_of_payload(payload: dict[str, object]) -> object:
    """Return the pricing snapshot embedded in one spool payload, if any."""
    draft = payload.get("draft_payload")
    if not isinstance(draft, dict):
        return None
    return typ.cast("dict[str, object]", draft).get("pricing_snapshot")


async def _spool_row(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> tuple[WorkflowCheckpointStatus, dict[str, object]] | None:
    """Return the single spool row's status and payload for *run_id*."""
    rows = await retention_race._spool_rows(factory, run_id)
    return None if not rows else rows[0]


async def _has_row(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> bool:
    """Report whether a committed spool row exists for *run_id*."""
    return await _spool_row(factory, run_id) is not None


async def _has_snapshot_row(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> bool:
    """Report whether the spool row carries a selected pricing snapshot."""
    row = await _spool_row(factory, run_id)
    return row is not None and _snapshot_of_payload(row[1]) is not None


@dc.dataclass(slots=True)
class _SnapshotRaceCase:
    """Launcher, run, gates, catalogue, spool, and refusing factory."""

    factory: async_sessionmaker[AsyncSession]
    run_id: uuid.UUID
    fault: failed_race._PreservationFault
    gate: DraftWriteGate
    catalogue: _GatedCatalogue
    refusing: initial_race._RefusingRearmFactory
    spool: _StallingSpool
    run_launcher: InProcessGenerationRunLauncher


async def _snapshot_race_case(
    factory: async_sessionmaker[AsyncSession],
    directory: pathlib.Path,
) -> _SnapshotRaceCase:
    """Persist a pending run and launch it with May and June cards."""
    pricing_pin_race._write_card(
        directory,
        filename="openai-2026-05.yaml",
        effective_from=_MAY_CARD,
        rates={"input_tokens": 2, "output_tokens": 3},
    )
    pricing_pin_race._write_card(
        directory,
        filename="openai-2026-06.yaml",
        effective_from=_JUNE_CARD,
        rates={"input_tokens": 10, "output_tokens": 10},
    )
    run_id, _ = await prepare_pending_run(factory)
    draft = draft_result(valid_tei())
    provider_usage = draft.provider_call_usage
    assert provider_usage is not None, "draft fixture needs provider usage"
    draft = dc.replace(
        draft,
        provider_call_usage=dc.replace(provider_usage, started_at=None),
    )
    fault = failed_race._PreservationFault()
    gate = DraftWriteGate(fail=True)
    refusing = initial_race._RefusingRearmFactory(factory, run_id)
    spool = _StallingSpool(SqlAlchemyGenerationUsageSpool(factory))
    catalogue = _GatedCatalogue(directory)
    run_launcher = dc.replace(
        launcher(factory, RecordingDraftGenerator(draft)),
        lease=LeaseSettings(lease_seconds=6.0, margin_seconds=1.0),
        clock=_BillingClock(),
        cost_recorder_factory=pricing_pin_race._cost_recorder_factory(catalogue),
        uow_factory=lambda: FaultingUnitOfWork(factory, fault, gate),
        usage_spool=spool,
        usage_hold_session_factory=typ.cast(
            "async_sessionmaker[AsyncSession]", refusing
        ),
    )
    # The retained usage keeps the short hold lifetime for a fast refused
    # re-arm, while the run's own lease is long enough that no execution
    # deadline can mask whether the refreshed offer reached the spool.
    run_launcher.lease = LeaseSettings(lease_seconds=60.0, margin_seconds=1.0)
    await run_launcher.launch(run_id)
    return _SnapshotRaceCase(
        factory, run_id, fault, gate, catalogue, refusing, spool, run_launcher
    )


async def _refused_spool_waits_for_snapshot(case: _SnapshotRaceCase) -> None:
    """Drive the refused offer to a snapshot-bearing row while the save stalls."""
    await asyncio.wait_for(case.catalogue.entered.wait(), _TIMEOUT_SECONDS)
    case.refusing.armed = True
    await asyncio.wait_for(case.refusing.failed.wait(), _TIMEOUT_SECONDS)
    await asyncio.wait_for(case.spool.stalled.wait(), _TIMEOUT_SECONDS)
    await failed_race._wait_for(
        functools.partial(_has_row, case.factory, case.run_id),
        description="a refused offer commits a provisional spool row",
    )
    first = case.spool.first
    assert first is not None, "the refused re-arm must offer a draft"
    assert first.captured_at == _PROVISIONAL, first.captured_at
    assert first.draft_payload.get("pricing_snapshot") is None, first
    row = await _spool_row(case.factory, case.run_id)
    assert row is not None, "the committed provisional row is missing"
    assert row[0] is WorkflowCheckpointStatus.SUSPENDED, row
    assert row[1].get("captured_at") == _PROVISIONAL.isoformat(), row[1]
    assert _snapshot_of_payload(row[1]) is None, row[1]

    case.catalogue.release.set()
    await asyncio.wait_for(case.gate.started.wait(), _TIMEOUT_SECONDS)
    await failed_race._wait_for(
        functools.partial(_has_snapshot_row, case.factory, case.run_id),
        description="the refreshed offer stores the selected snapshot",
    )
    case.spool.release.set()
    await asyncio.wait_for(case.spool.first_done.wait(), _TIMEOUT_SECONDS)
    row = await _spool_row(case.factory, case.run_id)
    assert row is not None, "the spool row disappeared"
    assert row[0] is WorkflowCheckpointStatus.SUSPENDED, row
    assert row[1].get("captured_at") == _EVENT_INSTANT.isoformat(), row[1]
    snapshot = _snapshot_of_payload(row[1])
    assert isinstance(snapshot, dict), row[1]
    snapshot_fields = typ.cast("dict[str, object]", snapshot)
    assert snapshot_fields.get("effective_from") == _JUNE_CARD.isoformat(), snapshot


async def _assert_snapshot_survives_recovery(
    case: _SnapshotRaceCase,
    directory: pathlib.Path,
    change: str,
) -> None:
    """Change the June card, sweep, and assert selected pricing is replayed."""
    card = directory / "openai-2026-06.yaml"
    if change == "removed":
        card.unlink()
    else:
        pricing_pin_race._write_card(
            directory,
            filename="openai-2026-06.yaml",
            effective_from=_JUNE_CARD,
            rates={"input_tokens": 100, "output_tokens": 200},
        )
    report = await asyncio.wait_for(
        pricing_pin_race._service(case.factory, directory).sweep(),
        _TIMEOUT_SECONDS,
    )
    assert report.reclaimed == 1, report
    assert report.unledgered_drafts == 0, report
    ledger = await pricing_pin_race._ledger_rows(case.factory, case.run_id)
    assert [row.scope for row in ledger] == ["provider_call", "task"], ledger
    assert ledger[0].computed_cost_minor == 300, ledger[0]
    assert ledger[0].recorded_at == _EVENT_INSTANT, ledger[0]
    assert ledger[0].billing_period_key == "2026-06", ledger[0]
    pins = await pricing_pin_race._pin_rows(case.factory, case.run_id)
    assert len(pins) == 1, pins
    assert pins[0].billing_period_key == "2026-06", pins[0]
    snapshot = await cost_instants._pinned_snapshot(case.factory, pins[0])
    assert snapshot.effective_from == _JUNE_CARD, snapshot.effective_from
    run, events = await cost_instants._terminal_run(case.factory, case.run_id)
    assert run.status is GenerationRunStatus.FAILED, run.status
    draft_instants = [at for kind, at in events if kind == "draft.generated"]
    assert draft_instants == [_EVENT_INSTANT], events
    rows = await retention_race._spool_rows(case.factory, case.run_id)
    assert rows[0][0] is WorkflowCheckpointStatus.RESUMED, rows


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["removed", "edited"])
async def test_refused_rearm_spools_selected_snapshot_across_period_boundary(
    postgres_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
    change: str,
) -> None:
    """A spool offer racing selection keeps the snapshot and June instant."""
    case = await _snapshot_race_case(postgres_factory, tmp_path)
    closed = False
    try:
        await _refused_spool_waits_for_snapshot(case)
        case.gate.release.set()
        await asyncio.wait_for(case.run_launcher.drain(), _TIMEOUT_SECONDS)
        assert case.fault.failures >= 3, "the initial attempts must fail"
        holds = shared_holds(
            typ.cast("async_sessionmaker[AsyncSession]", case.refusing)
        )
        assert holds.is_held(case.run_id), "the retained draft must keep the hold"
        status, kinds = await failed_race._load(case.factory, case.run_id)
        assert status is GenerationRunStatus.RUNNING, (status, kinds)
        assert kinds == ["run.started"], kinds
        assert await failed_race._draft_event_count(case.factory, case.run_id) == 0, (
            "the interrupted event write must leave no committed draft event"
        )
        rows = await retention_race._spool_rows(case.factory, case.run_id)
        assert len(rows) == 1, rows
        assert rows[0][0] is WorkflowCheckpointStatus.SUSPENDED, rows
        assert _snapshot_of_payload(rows[0][1]) is not None, rows

        # Shutdown with the fault live drops the retained draft and releases
        # the hold, leaving the selected snapshot only in the spool row.
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)
        closed = True
        assert not holds.is_held(case.run_id), "shutdown must release the hold"
        rows = await retention_race._spool_rows(case.factory, case.run_id)
        assert len(rows) == 1, rows
        assert rows[0][0] is WorkflowCheckpointStatus.SUSPENDED, rows
        assert _snapshot_of_payload(rows[0][1]) is not None, rows
        await _assert_snapshot_survives_recovery(case, tmp_path, change)
    finally:
        case.catalogue.release.set()
        case.spool.release.set()
        case.gate.release.set()
        if not closed:
            await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)

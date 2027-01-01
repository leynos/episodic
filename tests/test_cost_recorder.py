"""Tests for the cost recorder coordinator.

These tests drive `CostRecorder` from ``episodic.cost.recorder`` with the
recording fakes from ``tests.fixtures.cost``, so no database is involved. They
protect historical cost: a run pinned to a snapshot keeps its rates after the
catalogue drifts, and a pin for another service kind or operation is refused
with `PricingSnapshotIntegrityError` and one ``pin_refused`` warning. Unpinned
calls persist their snapshot before the ledger row that references it, and they
resolve prices at the instant the call was recorded.
"""

import dataclasses as dc
import datetime as dt

import pytest

from episodic.cost import (
    CurrencyCode,
    PricingSnapshotIntegrityError,
    PricingSourceKind,
)
from episodic.cost import recorder as recorder_module
from episodic.cost.engine import PricingEngine
from episodic.cost.ports import (
    BillingPeriodKey,
    IdempotencyKey,
    PricingModel,
    PricingSnapshotId,
    UsageSource,
)
from episodic.cost.pricing_snapshot import (
    MeteredRate,
    PricedService,
    PricingSnapshot,
    PricingSubject,
    UsageUnit,
)
from episodic.cost.recorder import (
    CostProviderOperation,
    CostRecorder,
    ProviderCallRecord,
)
from tests.fixtures.cost import (
    RecordingLedger,
    RecordingSnapshots,
    surrogate_snapshot_id,
)


def _snapshot(*, input_token_rate: int) -> PricingSnapshot:
    """Build an immutable pricing snapshot for recorder tests.

    Parameters
    ----------
    input_token_rate
        Minor units charged per one million ``input_tokens``.

    Returns
    -------
    PricingSnapshot
        Immutable pricing snapshot with fixed test values.
    """
    return PricingSnapshot(
        service_kind=PricedService.LLM,
        provider_name="openai",
        model="gpt-4o-mini",
        operation="chat_completions",
        source_kind=PricingSourceKind.PROVIDER_RATE_CARD,
        currency=CurrencyCode("USD"),
        rates={
            "input_tokens": MeteredRate.reduced(
                input_token_rate,
                1_000_000,
                UsageUnit.TOKEN,
            ),
        },
        source_metadata={"source": "test"},
        retrieved_at=dt.datetime(2026, 6, 4, tzinfo=dt.UTC),
    )


@dc.dataclass(frozen=True, slots=True)
class _DriftingCatalogue:
    """Catalogue fake that always resolves the latest authored snapshot."""

    latest_snapshot: PricingSnapshot
    resolved_at: list[dt.datetime | None] = dc.field(default_factory=list)

    async def resolve(
        self,
        subject: PricingSubject,
        *,
        at: dt.datetime | None = None,
    ) -> PricingSnapshot:
        """Return the latest resolvable snapshot, recording the cutoff."""
        del subject
        self.resolved_at.append(at)
        return self.latest_snapshot


def _provider_call_record() -> ProviderCallRecord:
    """Build a provider-call record with fixed test values."""
    return ProviderCallRecord(
        idempotency_key=IdempotencyKey("run:abc:node:planner:call:1:attempt:0"),
        parent_cost_entry_id=None,
        provider_type=PricedService.LLM,
        provider_name="openai",
        model="gpt-4o-mini",
        workflow_node="planner",
        operation="chat_completions",
        usage={"input_tokens": 3},
        usage_source=UsageSource.PROVIDER,
        usage_complete=True,
        pricing_model=PricingModel.PAYG,
        retry_attempt=0,
        billing_period_key=BillingPeriodKey("2026-06"),
        workflow_run_id="run-abc",
        recorded_at=dt.datetime(2026, 6, 4, tzinfo=dt.UTC),
    )


def test_provider_call_rejects_naive_timestamp_at_construction() -> None:
    """Reject an ambiguous pricing instant before resolving a snapshot."""
    record = _provider_call_record()
    with pytest.raises(
        ValueError,
        match="provider call recorded_at must include timezone information",
    ):
        dc.replace(record, recorded_at=record.recorded_at.replace(tzinfo=None))


@pytest.mark.asyncio
async def test_cost_recorder_prices_provider_call_with_pinned_snapshot() -> None:
    """Existing run pins keep historical rates even after catalogue drift."""
    pinned_snapshot = _snapshot(input_token_rate=1_000_000)
    latest_snapshot = _snapshot(input_token_rate=9_000_000)
    ledger = RecordingLedger(pinned_snapshot_id=surrogate_snapshot_id(pinned_snapshot))
    snapshots = RecordingSnapshots(snapshot=pinned_snapshot)
    recorder = CostRecorder(
        ledger=ledger,
        snapshots=snapshots,
        pricing_catalogue=_DriftingCatalogue(latest_snapshot=latest_snapshot),
        pricing_engine=PricingEngine(),
    )

    await recorder.record_provider_call(_provider_call_record())

    assert ledger.recorded_call is not None, "Expected value to be present"
    assert ledger.recorded_call.pricing_snapshot_id == surrogate_snapshot_id(
        pinned_snapshot
    ), "recorder must use the pinned snapshot identifier"
    assert ledger.recorded_call.computed_cost_minor == 3, (
        "cost must be computed from the pinned 1_000_000 rate, not drifted rates"
    )
    assert snapshots.calls == [("get", surrogate_snapshot_id(pinned_snapshot))], (
        "pinned calls must read the stored snapshot rather than the catalogue"
    )


@pytest.mark.asyncio
async def test_call_selected_snapshot_overrides_a_run_pin() -> None:
    """A call's own captured snapshot prices it even when the run is pinned."""
    pinned_snapshot = _snapshot(input_token_rate=1_000_000)
    selected_snapshot = _snapshot(input_token_rate=9_000_000)
    ledger = RecordingLedger(pinned_snapshot_id=surrogate_snapshot_id(pinned_snapshot))
    snapshots = RecordingSnapshots(snapshot=pinned_snapshot)
    recorder = CostRecorder(
        ledger=ledger,
        snapshots=snapshots,
        pricing_catalogue=_DriftingCatalogue(latest_snapshot=pinned_snapshot),
        pricing_engine=PricingEngine(),
    )
    record = dc.replace(
        _provider_call_record(),
        selected_snapshot=selected_snapshot,
    )

    await recorder.record_provider_call(record)

    assert ledger.recorded_call is not None, "Expected value to be present"
    assert ledger.recorded_call.pricing_snapshot_id == surrogate_snapshot_id(
        selected_snapshot
    ), "the call must use its captured snapshot rather than the run pin"
    assert ledger.recorded_call.computed_cost_minor == 27, (
        "cost must be computed from the captured 9_000_000 rate"
    )
    assert snapshots.calls == [("ensure", surrogate_snapshot_id(selected_snapshot))], (
        "only the captured snapshot is persisted; the run pin is not read"
    )


def test_call_record_rejects_a_snapshot_for_another_subject() -> None:
    """A selected snapshot that prices another subject is refused at build."""
    other = dc.replace(_snapshot(input_token_rate=1_000_000), operation="synthesize")
    with pytest.raises(ValueError, match="selected snapshot prices"):
        dc.replace(_provider_call_record(), selected_snapshot=other)


def _capture_pin_refusals(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, tuple[object, ...]]]:
    """Record the warnings the recorder emits through the logging port."""
    emitted: list[tuple[str, tuple[object, ...]]] = []

    def _record(_logger: object, template: str, *args: object) -> None:
        """Keep the template and its arguments for later assertion."""
        emitted.append((template, args))

    monkeypatch.setattr(recorder_module, "log_warning", _record)
    return emitted


@pytest.mark.parametrize(
    "other_subject",
    [
        # The pin key omits the service kind, so two kinds that share every
        # other subject field collide in the ledger. This is the mismatch a
        # stored pin can actually produce.
        pytest.param(
            dc.replace(
                _snapshot(input_token_rate=1_000_000),
                service_kind=PricedService.TTS,
            ),
            id="service-kind-only",
        ),
        pytest.param(
            dc.replace(
                _snapshot(input_token_rate=1_000_000),
                operation="synthesize",
            ),
            id="operation-only",
        ),
    ],
)
@pytest.mark.asyncio
async def test_cost_recorder_rejects_a_pin_for_another_subject(
    monkeypatch: pytest.MonkeyPatch,
    other_subject: PricingSnapshot,
) -> None:
    """A pin that prices another subject must not price this call."""
    pinned_snapshot = _snapshot(input_token_rate=1_000_000)
    assert other_subject.subject != pinned_snapshot.subject, (
        "each variant must differ from the requested subject"
    )
    ledger = RecordingLedger(pinned_snapshot_id=surrogate_snapshot_id(other_subject))
    recorder = CostRecorder(
        ledger=ledger,
        snapshots=RecordingSnapshots(snapshot=other_subject),
        pricing_catalogue=_DriftingCatalogue(latest_snapshot=pinned_snapshot),
        pricing_engine=PricingEngine(),
    )
    refusals = _capture_pin_refusals(monkeypatch)
    request = _provider_call_record()
    requested = pinned_snapshot.subject

    with pytest.raises(PricingSnapshotIntegrityError, match="prices"):
        await recorder.record_provider_call(request)

    assert ledger.recorded_call is None, "a mismatched pin must not record a cost"
    assert len(refusals) == 1, f"a refused pin must be reported once: {refusals!r}"
    template, args = refusals[0]
    assert "pin_refused" in template, (
        f"the diagnostic must be identifiable by name, got {template!r}"
    )
    assert args[0] == request.workflow_run_id, (
        "the diagnostic must name the run that pinned the snapshot"
    )
    assert args[1] == surrogate_snapshot_id(other_subject), (
        "the diagnostic must name the refused snapshot"
    )
    assert args[2] == other_subject.subject, (
        "the diagnostic must name the subject the pin prices"
    )
    assert args[3] == requested, (
        "the diagnostic must name the subject the call requested"
    )


@pytest.mark.asyncio
async def test_cost_recorder_persists_snapshot_for_unpinned_provider_call() -> None:
    """Unpinned calls persist the resolved snapshot before the ledger row."""
    latest_snapshot = _snapshot(input_token_rate=1_000_000)
    calls: list[tuple[str, PricingSnapshotId]] = []
    ledger = RecordingLedger(pinned_snapshot_id=None, calls=calls)
    snapshots = RecordingSnapshots(snapshot=latest_snapshot, calls=calls)
    recorder = CostRecorder(
        ledger=ledger,
        snapshots=snapshots,
        pricing_catalogue=_DriftingCatalogue(latest_snapshot=latest_snapshot),
        pricing_engine=PricingEngine(),
    )

    await recorder.record_provider_call(_provider_call_record())

    stored_id = surrogate_snapshot_id(latest_snapshot)
    assert snapshots.ensured_snapshots == [latest_snapshot], (
        "unpinned calls must persist the resolved snapshot before recording"
    )
    assert calls == [("ensure", stored_id), ("record_call", stored_id)], (
        f"the snapshot must be persisted before the ledger references it; got {calls!r}"
    )
    assert ledger.recorded_call is not None, "Expected value to be present"
    assert ledger.recorded_call.pricing_snapshot_id == stored_id, (
        "the ledger row must reference the persisted snapshot"
    )


@pytest.mark.asyncio
async def test_unpinned_call_resolves_at_its_recorded_instant() -> None:
    """A later rate change must not reprice a call captured earlier."""
    latest_snapshot = _snapshot(input_token_rate=1_000_000)
    catalogue = _DriftingCatalogue(latest_snapshot=latest_snapshot)
    recorder = CostRecorder(
        ledger=RecordingLedger(pinned_snapshot_id=None),
        snapshots=RecordingSnapshots(snapshot=latest_snapshot),
        pricing_catalogue=catalogue,
        pricing_engine=PricingEngine(),
    )

    await recorder.record_provider_call(_provider_call_record())

    assert catalogue.resolved_at == [dt.datetime(2026, 6, 4, tzinfo=dt.UTC)], (
        "an unpinned call must resolve at the instant it was captured"
    )


@pytest.mark.asyncio
async def test_cost_recorder_persists_snapshot_before_pinning() -> None:
    """The real pin method ensures the snapshot before writing the pin."""
    snapshot = _snapshot(input_token_rate=1_000_000)
    calls: list[tuple[str, PricingSnapshotId]] = []
    ledger = RecordingLedger(pinned_snapshot_id=None, calls=calls)
    snapshots = RecordingSnapshots(snapshot=snapshot, calls=calls)
    recorder = CostRecorder(
        ledger=ledger,
        snapshots=snapshots,
        pricing_catalogue=_DriftingCatalogue(latest_snapshot=snapshot),
        pricing_engine=PricingEngine(),
    )

    await recorder.pin_run_pricing(
        "run-pin-order",
        (
            CostProviderOperation(
                service_kind=PricedService.LLM,
                provider_name="openai",
                model="gpt-4o-mini",
                operation="chat_completions",
            ),
        ),
        BillingPeriodKey("2026-06"),
    )

    assert calls == [
        ("ensure", surrogate_snapshot_id(snapshot)),
        ("pin", surrogate_snapshot_id(snapshot)),
    ], f"the snapshot must be persisted before it is pinned; got {calls!r}"


@pytest.mark.asyncio
async def test_resolved_snapshot_pins_without_resolving_catalogue() -> None:
    """A snapshot selected earlier pins directly after the catalogue drifts."""
    captured = dt.datetime(2026, 5, 31, 23, 30, tzinfo=dt.UTC)
    drifted = _snapshot(input_token_rate=9_000_000)
    catalogue = _DriftingCatalogue(latest_snapshot=drifted)
    calls: list[tuple[str, PricingSnapshotId]] = []
    ledger = RecordingLedger(pinned_snapshot_id=None, calls=calls)
    snapshots = RecordingSnapshots(snapshot=drifted, calls=calls)
    recorder = CostRecorder(
        ledger=ledger,
        snapshots=snapshots,
        pricing_catalogue=catalogue,
        pricing_engine=PricingEngine(),
    )
    operation = CostProviderOperation(
        service_kind=PricedService.LLM,
        provider_name="openai",
        model="gpt-4o-mini",
        operation="chat_completions",
    )

    resolved = await recorder.resolve_pricing_snapshot(operation, at=captured)
    await recorder.pin_run_pricing(
        "run-selected",
        (resolved.pinned_operation,),
        BillingPeriodKey("2026-05"),
        at=captured,
    )

    assert resolved.snapshot == drifted, resolved
    assert catalogue.resolved_at == [captured], catalogue.resolved_at
    assert snapshots.ensured_snapshots == [drifted], snapshots.ensured_snapshots
    assert calls == [
        ("ensure", surrogate_snapshot_id(drifted)),
        ("pin", surrogate_snapshot_id(drifted)),
    ], calls

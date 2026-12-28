"""Tests for captured-instant pricing and roll-up timing in the cost recorder.

These tests drive `CostRecorder` with the in-memory fakes from
``tests.test_cost_recorder`` so they can assert that a partial, delayed
terminal path preserves the captured call instant for card selection,
billing period, and roll-up timestamps.
"""

import datetime as dt
import uuid

import pytest

from episodic.cost.engine import PricingEngine
from episodic.cost.ports import BillingPeriodKey, PricingSnapshotId
from episodic.cost.pricing_snapshot import PricedService
from episodic.cost.primitives import billing_period_key_for
from episodic.cost.recorder import CostProviderOperation, CostRecorder
from episodic.generation.draft_cost_recording import (
    DraftCostRecord,
    record_draft_cost,
)
from episodic.llm import LLMUsage
from tests.fixtures.cost import (
    RecordingLedger,
    RecordingSnapshots,
    surrogate_snapshot_id,
)
from tests.generation_run_persistence_support import RecordingCostRecorder
from tests.test_cost_recorder import _DriftingCatalogue, _snapshot


def _operation() -> CostProviderOperation:
    """Return the LLM operation paired with the test snapshot."""
    return CostProviderOperation(
        service_kind=PricedService.LLM,
        provider_name="openai",
        model="gpt-4o-mini",
        operation="chat_completions",
    )


@pytest.mark.asyncio
async def test_pin_run_pricing_resolves_at_the_captured_instant() -> None:
    """Pins selected for a late draft use the captured call instant."""
    snapshot = _snapshot(input_token_rate=1_000_000)
    catalogue = _DriftingCatalogue(latest_snapshot=snapshot)
    calls: list[tuple[str, PricingSnapshotId]] = []
    ledger = RecordingLedger(pinned_snapshot_id=None, calls=calls)
    recorder = CostRecorder(
        ledger=ledger,
        snapshots=RecordingSnapshots(snapshot=snapshot, calls=calls),
        pricing_catalogue=catalogue,
        pricing_engine=PricingEngine(),
    )
    captured = dt.datetime(2026, 5, 31, 23, 30, tzinfo=dt.UTC)

    await recorder.pin_run_pricing(
        "run-captured",
        (_operation(),),
        BillingPeriodKey(captured.strftime("%Y-%m")),
        at=captured,
    )

    assert catalogue.resolved_at == [captured], (
        "pinning must resolve at the captured call instant"
    )
    assert calls == [
        ("ensure", surrogate_snapshot_id(snapshot)),
        ("pin", surrogate_snapshot_id(snapshot)),
    ], calls


@pytest.mark.asyncio
async def test_finalize_run_uses_captured_instant_for_rollup() -> None:
    """A late roll-up carries the captured call instant and billing period."""
    captured = dt.datetime(2026, 5, 31, 23, 30, tzinfo=dt.UTC)
    snapshot = _snapshot(input_token_rate=1_000_000)
    ledger = RecordingLedger()
    recorder = CostRecorder(
        ledger=ledger,
        snapshots=RecordingSnapshots(snapshot=snapshot),
        pricing_catalogue=_DriftingCatalogue(latest_snapshot=snapshot),
        pricing_engine=PricingEngine(),
    )

    await recorder.finalize_run("run-captured", "draft", recorded_at=captured)

    assert ledger.recorded_rollup is not None, "Expected a recorded roll-up"
    assert ledger.recorded_rollup.recorded_at == captured, ledger.recorded_rollup
    assert ledger.recorded_rollup.billing_period_key == BillingPeriodKey("2026-05"), (
        ledger.recorded_rollup
    )


@pytest.mark.asyncio
async def test_pin_run_pricing_rejects_naive_captured_instant() -> None:
    """A naive captured instant must not select pricing or billing."""
    snapshot = _snapshot(input_token_rate=1_000_000)
    recorder = CostRecorder(
        ledger=RecordingLedger(),
        snapshots=RecordingSnapshots(snapshot=snapshot),
        pricing_catalogue=_DriftingCatalogue(latest_snapshot=snapshot),
        pricing_engine=PricingEngine(),
    )

    with pytest.raises(ValueError, match="at must be timezone-aware"):
        await recorder.pin_run_pricing(
            "run-naive",
            (_operation(),),
            BillingPeriodKey("2026-05"),
            at=dt.datetime(2026, 5, 31, 23, 30),  # ruff: ignore[call-datetime-without-tzinfo] - naive on purpose.
        )


@pytest.mark.asyncio
async def test_finalize_run_rejects_naive_recorded_at() -> None:
    """A naive roll-up instant must not be persisted."""
    snapshot = _snapshot(input_token_rate=1_000_000)
    recorder = CostRecorder(
        ledger=RecordingLedger(),
        snapshots=RecordingSnapshots(snapshot=snapshot),
        pricing_catalogue=_DriftingCatalogue(latest_snapshot=snapshot),
        pricing_engine=PricingEngine(),
    )

    with pytest.raises(ValueError, match="recorded_at must be timezone-aware"):
        await recorder.finalize_run(
            "run-naive",
            "draft",
            recorded_at=dt.datetime(2026, 5, 31, 23, 30),  # ruff: ignore[call-datetime-without-tzinfo] - naive on purpose.
        )


@pytest.mark.parametrize(
    ("instant", "expected"),
    [
        (
            dt.datetime(
                2026, 5, 31, 23, 30, tzinfo=dt.timezone(dt.timedelta(hours=-2))
            ),
            "2026-06",
        ),
        (
            dt.datetime(2026, 6, 1, 0, 30, tzinfo=dt.timezone(dt.timedelta(hours=2))),
            "2026-05",
        ),
    ],
    ids=["positive-offset-next-utc-month", "negative-offset-previous-utc-month"],
)
def test_billing_period_key_uses_utc_month_for_offset_instants(
    instant: dt.datetime,
    expected: str,
) -> None:
    """A non-UTC offset must not shift the billing month from the UTC instant."""
    assert billing_period_key_for(instant) == BillingPeriodKey(expected), instant


@pytest.mark.asyncio
async def test_finalize_run_uses_utc_month_for_offset_instant() -> None:
    """A roll-up captured at a non-UTC offset takes the UTC billing month."""
    captured = dt.datetime(
        2026, 5, 31, 23, 30, tzinfo=dt.timezone(dt.timedelta(hours=-2))
    )
    snapshot = _snapshot(input_token_rate=1_000_000)
    ledger = RecordingLedger()
    recorder = CostRecorder(
        ledger=ledger,
        snapshots=RecordingSnapshots(snapshot=snapshot),
        pricing_catalogue=_DriftingCatalogue(latest_snapshot=snapshot),
        pricing_engine=PricingEngine(),
    )

    await recorder.finalize_run("run-offset", "draft", recorded_at=captured)

    assert ledger.recorded_rollup is not None, "Expected a recorded roll-up"
    assert ledger.recorded_rollup.recorded_at == captured, ledger.recorded_rollup
    assert ledger.recorded_rollup.billing_period_key == BillingPeriodKey("2026-06"), (
        ledger.recorded_rollup
    )


@pytest.mark.asyncio
async def test_record_draft_cost_uses_utc_month_for_offset_instant() -> None:
    """Draft costs captured at an offset take the UTC billing month."""
    captured = dt.datetime(
        2026, 5, 31, 23, 30, tzinfo=dt.timezone(dt.timedelta(hours=-2))
    )
    recorder = RecordingCostRecorder()
    record = DraftCostRecord(
        run_id=uuid.uuid4(),
        model="gpt-4o-mini",
        usage=LLMUsage(input_tokens=10, output_tokens=20, total_tokens=30),
        provider_name="openai",
        provider_operation="chat_completions",
        provider_response_id="resp-offset",
        recorded_at=captured,
    )

    await record_draft_cost(recorder, record)

    assert len(recorder.pins) == 1, recorder.pins
    _, _, billing_period = recorder.pins[0]
    assert billing_period == BillingPeriodKey("2026-06"), recorder.pins
    assert recorder.pin_instants == [captured], recorder.pin_instants
    assert len(recorder.provider_calls) == 1, recorder.provider_calls
    provider_call = recorder.provider_calls[0]
    assert provider_call.billing_period_key == BillingPeriodKey("2026-06"), (
        provider_call
    )
    assert provider_call.recorded_at == captured, provider_call
    assert recorder.finalized_instants == [captured], recorder.finalized_instants

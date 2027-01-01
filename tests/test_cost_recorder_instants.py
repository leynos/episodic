"""Tests for captured-instant pricing and roll-up timing in the cost recorder.

These tests drive `CostRecorder` with the in-memory fakes from
``tests.test_cost_recorder`` so they can assert that a partial, delayed
terminal path preserves the captured call instant for card selection,
billing period, and roll-up timestamps.
"""

import datetime as dt
import typing as typ
import uuid

import pytest

from episodic.cost.engine import PricingEngine
from episodic.cost.ports import (
    BillingPeriodKey,
    PricingSnapshotId,
    TaskRollupLedgerEntry,
)
from episodic.cost.pricing_snapshot import PricedService
from episodic.cost.primitives import billing_period_key_for
from episodic.cost.recorder import CostProviderOperation, CostRecorder
from episodic.generation.draft_cost_recording import (
    DraftCostRecord,
    finalize_run_rollup,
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

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _operation() -> CostProviderOperation:
    """Return the LLM operation paired with the test snapshot."""
    return CostProviderOperation(
        service_kind=PricedService.LLM,
        provider_name="openai",
        model="gpt-4o-mini",
        operation="chat_completions",
    )


def _recorder() -> tuple[CostRecorder, RecordingLedger]:
    """Return a recorder and ledger wired to the fixed test snapshot."""
    snapshot = _snapshot(input_token_rate=1_000_000)
    ledger = RecordingLedger()
    recorder = CostRecorder(
        ledger=ledger,
        snapshots=RecordingSnapshots(snapshot=snapshot),
        pricing_catalogue=_DriftingCatalogue(latest_snapshot=snapshot),
        pricing_engine=PricingEngine(),
    )
    return recorder, ledger


async def _finalized_rollup(captured: dt.datetime) -> TaskRollupLedgerEntry:
    """Finalize a draft at *captured* and return its recorded roll-up."""
    recorder, ledger = _recorder()
    await recorder.finalize_run("run-captured", "draft", recorded_at=captured)
    assert ledger.recorded_rollup is not None, "Expected a recorded roll-up"
    return ledger.recorded_rollup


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
    rollup = await _finalized_rollup(captured)

    assert rollup.recorded_at == captured, rollup
    assert rollup.billing_period_key == BillingPeriodKey("2026-05"), rollup


async def _pin_with_naive(recorder: CostRecorder, naive: dt.datetime) -> None:
    """Call pin_run_pricing with an intentionally naive instant."""
    await recorder.pin_run_pricing(
        "run-naive",
        (_operation(),),
        BillingPeriodKey("2026-05"),
        at=naive,
    )


async def _finalize_with_naive(recorder: CostRecorder, naive: dt.datetime) -> None:
    """Call finalize_run with an intentionally naive instant."""
    await recorder.finalize_run("run-naive", "draft", recorded_at=naive)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call", "message"),
    [
        (_pin_with_naive, "at must be timezone-aware"),
        (_finalize_with_naive, "recorded_at must be timezone-aware"),
    ],
    ids=["pin", "finalize"],
)
async def test_naive_captured_instant_is_rejected(
    call: cabc.Callable[[CostRecorder, dt.datetime], cabc.Awaitable[None]],
    message: str,
) -> None:
    """A naive captured instant must not select pricing or billing."""
    recorder, _ = _recorder()
    naive = dt.datetime(2026, 5, 31, 23, 30)  # ruff: ignore[call-datetime-without-tzinfo] - naive on purpose.

    with pytest.raises(ValueError, match=message):
        await call(recorder, naive)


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
    rollup = await _finalized_rollup(captured)

    assert rollup.recorded_at == captured, rollup
    assert rollup.billing_period_key == BillingPeriodKey("2026-06"), rollup


@pytest.mark.asyncio
async def test_finalize_run_rollup_refuses_no_recorded_drafts() -> None:
    """A run with no recorded draft has no roll-up to finalize."""
    recorder = RecordingCostRecorder()

    with pytest.raises(ValueError, match="no recorded draft cost"):
        await finalize_run_rollup(recorder, uuid.uuid4(), [])

    assert not recorder.finalized, recorder.finalized


@pytest.mark.asyncio
async def test_record_draft_cost_uses_utc_month_for_offset_instant() -> None:
    """Draft costs and their roll-up use the captured instant's UTC month."""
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
    assert not recorder.finalized, "recording one draft must not finalize the run"

    await finalize_run_rollup(recorder, record.run_id, [record])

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

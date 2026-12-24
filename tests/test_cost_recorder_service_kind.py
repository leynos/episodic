"""Service-kind handling in the cost recorder's subject resolution.

These tests check three points where a service kind enters the recorder. A
provider-call record's ``provider_type`` selects the kind used to resolve its
subject. A raw string such as ``"llm"`` is rejected with a `ValueError` at
construction. `CostRecorder.pin_run_pricing` prices each operation under its
declared kind. The fakes come from ``tests.fixtures.cost``, and no database is
involved.
"""

import dataclasses as dc
import datetime as dt
import typing as typ

import pytest

from episodic.cost.engine import PricingEngine
from episodic.cost.ports import (
    BillingPeriodKey,
    IdempotencyKey,
    PricingModel,
    UsageSource,
)
from episodic.cost.pricing_snapshot import (
    PricedService,
    PricingSnapshot,
    PricingSubject,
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
    v1_pricing_snapshot,
)


@dc.dataclass(slots=True)
class _RecordingCatalogue:
    """Catalogue fake recording the subjects it is asked to price."""

    snapshot: PricingSnapshot
    subjects: list[PricingSubject] = dc.field(default_factory=list)

    async def resolve(
        self,
        subject: PricingSubject,
        *,
        at: dt.datetime | None = None,
    ) -> PricingSnapshot:
        """Capture the subject and return a snapshot that prices it."""
        del at
        self.subjects.append(subject)
        return dc.replace(
            self.snapshot,
            service_kind=subject.service_kind,
            provider_name=subject.provider_name,
            model=subject.model,
            operation=subject.operation,
        )


def _record(
    provider_type: PricedService = PricedService.LLM,
) -> ProviderCallRecord:
    """Build a provider-call record with the supplied provider type."""
    return ProviderCallRecord(
        idempotency_key=IdempotencyKey("run:abc:node:planner:call:1:attempt:0"),
        parent_cost_entry_id=None,
        provider_type=provider_type,
        provider_name="openai",
        model="gpt-4o-mini",
        workflow_node="planner",
        operation="chat_completions",
        usage={"input_tokens": 1},
        usage_source=UsageSource.PROVIDER,
        usage_complete=True,
        pricing_model=PricingModel.PAYG,
        retry_attempt=0,
        billing_period_key=BillingPeriodKey("2026-06"),
        workflow_run_id="run-abc",
        recorded_at=dt.datetime(2026, 6, 4, tzinfo=dt.UTC),
    )


def _recorder(
    catalogue: _RecordingCatalogue,
    ledger: RecordingLedger,
) -> CostRecorder:
    """Build a recorder wired to the supplied fakes."""
    return CostRecorder(
        ledger=ledger,
        snapshots=RecordingSnapshots(snapshot=v1_pricing_snapshot()),
        pricing_catalogue=catalogue,
        pricing_engine=PricingEngine(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("service_kind", tuple(PricedService))
async def test_unpinned_call_derives_service_kind_from_provider_type(
    service_kind: PricedService,
) -> None:
    """A provider-call record's provider type selects the service kind."""
    catalogue = _RecordingCatalogue(snapshot=v1_pricing_snapshot())

    await _recorder(catalogue, RecordingLedger()).record_provider_call(
        _record(service_kind)
    )

    assert catalogue.subjects[0].service_kind is service_kind, (
        f"the record must be priced as {service_kind!r}"
    )


@pytest.mark.parametrize("raw_value", ["audio", "llm"])
def test_unparsed_provider_type_is_rejected(raw_value: str) -> None:
    """A record holds a parsed service kind, never its raw representation."""
    with pytest.raises(ValueError, match=f"'{raw_value}' does not name"):
        _record(typ.cast("PricedService", raw_value))


@pytest.mark.asyncio
async def test_pin_run_pricing_uses_the_operation_service_kind() -> None:
    """Pinned operations name their service kind explicitly."""
    catalogue = _RecordingCatalogue(snapshot=v1_pricing_snapshot())
    ledger = RecordingLedger()

    await _recorder(catalogue, ledger).pin_run_pricing(
        "run-pin",
        (
            CostProviderOperation(
                service_kind=PricedService.TTS,
                provider_name="tts-vendor",
                model="voice-v1",
                operation="synthesize",
            ),
        ),
        BillingPeriodKey("2026-06"),
    )

    assert catalogue.subjects[0].service_kind is PricedService.TTS, (
        "a pinned operation must use its declared service kind"
    )
    tts_snapshot = dc.replace(
        v1_pricing_snapshot(),
        service_kind=PricedService.TTS,
        provider_name="tts-vendor",
        model="voice-v1",
        operation="synthesize",
    )
    assert ledger.calls == [("pin", surrogate_snapshot_id(tts_snapshot))], (
        "the pin must identify the snapshot that prices the TTS operation"
    )

"""Property tests for the cost-domain timestamp invariant.

Every cost type that carries an instant, and `parse_instant`, rejects a naive
datetime and accepts an aware one at any UTC offset. An instant also survives
a round trip through its ISO-8601 form.
"""

import collections.abc as cabc
import dataclasses as dc
import datetime as dt

import hypothesis.strategies as st
import pytest
from hypothesis import given

from episodic.cost import CurrencyCode
from episodic.cost._time import parse_instant
from episodic.cost.ports import (
    BillingPeriodKey,
    IdempotencyKey,
    LedgerScope,
    PricingModel,
    PricingSnapshotId,
    ProviderCallLedgerEntry,
    TaskRollupLedgerEntry,
    UsageSource,
)
from episodic.cost.pricing_snapshot import PricedService
from episodic.cost.recorder import ProviderCallRecord
from episodic.llm.ports import ProviderCallUsage
from tests.fixtures.cost import v1_pricing_snapshot
from tests.pricing_snapshot_hash_strategies import NAIVE_INSTANTS, OffsetlessZone

# Whole seconds cover every offset a real zone has used, including local mean
# time, and stay within the strict one-day limit that `timezone` imposes.
_OFFSETS = st.integers(min_value=-86_399, max_value=86_399).map(
    lambda seconds: dt.timezone(dt.timedelta(seconds=seconds))
)
_AWARE = st.tuples(NAIVE_INSTANTS, _OFFSETS).map(
    lambda pair: pair[0].replace(tzinfo=pair[1])
)
_NAIVE = st.tuples(NAIVE_INSTANTS, st.sampled_from((None, OffsetlessZone()))).map(
    lambda pair: pair[0].replace(tzinfo=pair[1])
)

type _Build = cabc.Callable[[dt.datetime], object]


def _usage(instant: dt.datetime) -> object:
    """Construct provider usage starting at the instant."""
    return ProviderCallUsage(
        usage_metrics={"input_tokens": 1},
        usage_source=UsageSource.PROVIDER,
        usage_complete=True,
        provider_response_id="response",
        finish_reason="stop",
        started_at=instant,
        latency_ms=1,
    )


def _record(instant: dt.datetime) -> object:
    """Construct a recording request captured at the instant."""
    return ProviderCallRecord(
        idempotency_key=IdempotencyKey("call"),
        parent_cost_entry_id=None,
        provider_type=PricedService.LLM,
        provider_name="openai",
        model="gpt-4o-mini",
        workflow_node="draft",
        operation="chat_completions",
        usage={"input_tokens": 1},
        usage_source=UsageSource.PROVIDER,
        usage_complete=True,
        pricing_model=PricingModel.PAYG,
        retry_attempt=0,
        billing_period_key=BillingPeriodKey("2026-06"),
        workflow_run_id="run",
        recorded_at=instant,
    )


def _call_entry(instant: dt.datetime) -> object:
    """Construct a provider-call ledger entry recorded at the instant."""
    return ProviderCallLedgerEntry(
        idempotency_key=IdempotencyKey("call"),
        parent_cost_entry_id=None,
        scope=LedgerScope.PROVIDER_CALL,
        provider_type=PricedService.LLM,
        provider_name="openai",
        workflow_node="draft",
        operation="chat_completions",
        pricing_snapshot_id=PricingSnapshotId("snapshot"),
        usage={"input_tokens": 1},
        usage_source=UsageSource.PROVIDER,
        usage_complete=True,
        computed_cost_minor=1,
        currency=CurrencyCode("USD"),
        pricing_model=PricingModel.PAYG,
        retry_attempt=0,
        billing_period_key=BillingPeriodKey("2026-06"),
        workflow_run_id="run",
        recorded_at=instant,
    )


def _rollup(instant: dt.datetime) -> object:
    """Construct a roll-up ledger entry recorded at the instant."""
    return TaskRollupLedgerEntry(
        idempotency_key=IdempotencyKey("rollup"),
        workflow_run_id="run",
        workflow_node=None,
        computed_cost_minor=1,
        currency=CurrencyCode("USD"),
        billing_period_key=BillingPeriodKey("2026-06"),
        recorded_at=instant,
    )


def _retrieved_snapshot(instant: dt.datetime) -> object:
    """Construct a pricing snapshot retrieved at the instant."""
    return dc.replace(v1_pricing_snapshot(), retrieved_at=instant)


def _effective_snapshot(instant: dt.datetime) -> object:
    """Construct a pricing snapshot effective from the instant."""
    return dc.replace(v1_pricing_snapshot(), effective_from=instant)


_CARRIERS: tuple[tuple[_Build, str], ...] = (
    (_usage, "started_at"),
    (_record, "recorded_at"),
    (_call_entry, "recorded_at"),
    (_rollup, "recorded_at"),
    (_retrieved_snapshot, "retrieved_at"),
    (_effective_snapshot, "effective_from"),
)
_CARRIER_IDS = tuple(build.__name__.lstrip("_") for build, _ in _CARRIERS)


@pytest.mark.hypothesis
@pytest.mark.parametrize(("build", "field"), _CARRIERS, ids=_CARRIER_IDS)
@given(instant=_AWARE)
def test_cost_types_accept_aware_instants_at_any_offset(
    build: _Build,
    field: str,
    instant: dt.datetime,
) -> None:
    """Construction keeps an aware instant exactly as supplied."""
    stored = getattr(build(instant), field)

    assert stored is instant, f"{field} changed from {instant!r} to {stored!r}"


@pytest.mark.hypothesis
@pytest.mark.parametrize(("build", "field"), _CARRIERS, ids=_CARRIER_IDS)
@given(instant=_NAIVE)
def test_cost_types_reject_naive_instants(
    build: _Build,
    field: str,
    instant: dt.datetime,
) -> None:
    """Construction refuses an instant with no UTC offset."""
    # The recording request words its error differently from the other types.
    with pytest.raises(ValueError, match=rf"{field} must .*timezone"):
        build(instant)


@pytest.mark.hypothesis
@given(instant=_AWARE)
def test_parse_instant_round_trips_aware_instants(instant: dt.datetime) -> None:
    """Parsing the ISO-8601 form restores the instant and its offset."""
    parsed = parse_instant(instant.isoformat(), error_message="naive")

    assert parsed == instant, f"{instant!r} parsed as the instant {parsed!r}"
    assert parsed.utcoffset() == instant.utcoffset(), (
        f"{instant!r} parsed with the offset {parsed.utcoffset()!r}"
    )


@pytest.mark.hypothesis
@given(instant=_NAIVE)
def test_parse_instant_rejects_naive_instants(instant: dt.datetime) -> None:
    """Text without a UTC offset is refused with the caller's message."""
    with pytest.raises(ValueError, match="offset required"):
        parse_instant(instant.isoformat(), error_message="offset required")

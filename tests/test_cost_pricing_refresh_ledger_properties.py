"""Hypothesis properties for revision-ledger deduplication."""

import asyncio
import datetime as dt

from hypothesis import given, settings
from hypothesis import strategies as st

from episodic.cost.pricing_refresh_ledger import RevisionLedgerCache
from tests.cost_pricing_refresh_test_support import (
    make_policy,
    make_refresh_observer,
)
from tests.cost_pricing_refresher_support import (
    BOUND_SUBJECT,
    NOW,
    FakeLedger,
    make_binding,
    make_snapshot,
)
from tests.generation_run_launcher_observation_support import RecordingMetrics

_STEP = dt.timedelta(hours=1)
_AMOUNTS = st.lists(
    st.integers(min_value=1, max_value=4),
    min_size=1,
    max_size=12,
)


def _amounts(ledger: FakeLedger) -> list[int]:
    """Return recorded amounts in stored order."""
    return [
        revision.snapshot.rates["requests"].amount_minor
        for revision in ledger.revisions_by_subject[BOUND_SUBJECT]
    ]


async def _check_record_sequence(amounts: list[int]) -> None:
    """Record generated candidates and assert dedupe idempotence."""
    binding = make_binding("pedante", BOUND_SUBJECT)
    ledger = FakeLedger()
    cache = RevisionLedgerCache(
        ledger,
        policy=make_policy(max_revisions_per_day=10_000),
        observer=make_refresh_observer(RecordingMetrics()),
    )
    await cache.load_revisions(binding)
    expected: list[int] = []
    for index, amount in enumerate(amounts):
        instant = NOW + index * _STEP
        candidate = make_snapshot(BOUND_SUBJECT, amount=amount, retrieved_at=instant)
        outcome = await cache.record_candidate(binding, candidate, instant)
        assert outcome.success, "recording must succeed"
        assert not outcome.churn_blocked, (
            "generated sequences must stay under the limit"
        )
        if not expected or expected[-1] != amount:
            expected.append(amount)
        assert _amounts(ledger) == expected, "only content changes record revisions"
        await cache.load_revisions(binding)
        recorded = len(ledger.recorded)
        repeat_instant = instant + dt.timedelta(minutes=1)
        repeat = await cache.record_candidate(
            binding,
            make_snapshot(
                BOUND_SUBJECT,
                amount=amount,
                retrieved_at=repeat_instant,
            ),
            repeat_instant,
        )
        assert repeat.success, "repeating the latest candidate must succeed"
        assert len(ledger.recorded) == recorded, "repeating a candidate must not append"
        assert _amounts(ledger) == expected, "the stored timeline must be unchanged"


@settings(max_examples=100, deadline=None)
@given(amounts=_AMOUNTS)
def test_record_candidate_dedupes_idempotently(amounts: list[int]) -> None:
    """Recording generated candidate sequences dedupes repeated latest content."""
    asyncio.run(_check_record_sequence(amounts))

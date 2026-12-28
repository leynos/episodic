"""Concurrency-boundary test for the churn breaker's subject lease."""

import asyncio
import contextlib
import datetime as dt
import typing as typ

import pytest

from episodic.cost.pricing_discovery_ports import StoredRevision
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

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.cost.pricing_discovery_ports import SubjectRevisions
    from episodic.cost.pricing_refresh_state import RefreshOutcome
    from episodic.cost.pricing_snapshot import PricingSnapshot, PricingSubject


class _ExclusiveFakeLedger(FakeLedger):
    """Fake ledger whose subject protocol serializes concurrent callers."""

    def __init__(self) -> None:
        """Seed one dated revision inside the rolling churn window."""
        seed_at = NOW - dt.timedelta(hours=1)
        seed = StoredRevision(
            snapshot=make_snapshot(
                BOUND_SUBJECT,
                amount=1,
                effective_from=seed_at,
                retrieved_at=seed_at,
            ),
            recorded_at=seed_at,
        )
        super().__init__({BOUND_SUBJECT: (seed,)})
        self._subject_lock = asyncio.Lock()

    @contextlib.asynccontextmanager
    async def subject_revisions(
        self,
        subject: PricingSubject,
    ) -> cabc.AsyncGenerator[SubjectRevisions]:
        """Hold one subject lease for the duration of the caller's block."""
        async with (
            self._subject_lock,
            super().subject_revisions(subject) as revisions,
        ):
            yield revisions


@pytest.mark.asyncio
async def test_overlapping_records_hold_the_churn_limit() -> None:
    """Two overlapping record attempts cannot both slip under the churn limit."""
    binding = make_binding("pedante", BOUND_SUBJECT)
    ledger = _ExclusiveFakeLedger()
    policy = make_policy(max_revisions_per_day=2)
    caches = (
        RevisionLedgerCache(
            ledger,
            policy=policy,
            observer=make_refresh_observer(RecordingMetrics()),
        ),
        RevisionLedgerCache(
            ledger,
            policy=policy,
            observer=make_refresh_observer(RecordingMetrics()),
        ),
    )
    candidates = (
        make_snapshot(BOUND_SUBJECT, amount=2, retrieved_at=NOW),
        make_snapshot(BOUND_SUBJECT, amount=3, retrieved_at=NOW),
    )
    for cache in caches:
        await cache.load_revisions(binding)
    barrier = asyncio.Barrier(2)

    async def attempt(
        cache: RevisionLedgerCache,
        candidate: PricingSnapshot,
    ) -> RefreshOutcome:
        """Start both attempts together and record one candidate."""
        await barrier.wait()
        return await cache.record_candidate(binding, candidate, NOW)

    outcomes = await asyncio.gather(
        attempt(caches[0], candidates[0]),
        attempt(caches[1], candidates[1]),
    )

    assert len(ledger.recorded) == 1, "only one racing candidate may record"
    assert sum(outcome.churn_blocked for outcome in outcomes) == 1, (
        "the second racing candidate must be blocked by the churn breaker"
    )
    assert len(ledger.revisions_by_subject[BOUND_SUBJECT]) == 2, (
        "the stored timeline must hold the seed and one new revision"
    )

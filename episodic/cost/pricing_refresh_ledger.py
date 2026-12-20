"""Ledger-backed revision cache and recording for pricing discovery refreshes.

`RevisionLedgerCache` owns the refresher's incremental revision cache,
high-water marks, churn-breaker checks, reverted-revision detection, and
archival calls. Keeping ledger interactions here lets the refresher remain a
thin scheduler within the repository's file-size limit.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import typing as typ

from episodic.cost.pricing_discovery_ports import (
    PricingLedgerUnavailableError,
    PricingRevisionLedgerPort,
    PricingSnapshotIntegrityError,
    StoredRevision,
)
from episodic.cost.pricing_refresh_state import (
    RefreshOutcome,
    RefreshPolicy,
    classify_refresh_failure,
)
from episodic.cost.pricing_selection import has_same_pricing_content, next_revision

if typ.TYPE_CHECKING:
    from episodic.cost.pricing_discovery_ports import (
        EvaluatorPricingBinding,
        SubjectRevisions,
    )
    from episodic.cost.pricing_snapshot import PricingSnapshot, PricingSubject
    from episodic.cost.pricing_snapshot_ports import SnapshotEnsureOutcome
    from episodic.observability import ValueMetricsPort

_EARLIEST = dt.datetime.min.replace(tzinfo=dt.UTC)
_REVISION_WINDOW = dt.timedelta(hours=24)


@dc.dataclass(frozen=True, slots=True)
class _RecordedCandidate:
    """Marker for a candidate recorded under the subject lock."""

    reverted: bool = False


class RevisionLedgerCache:
    """Cache and record one refresher's discovered pricing revisions."""

    def __init__(
        self,
        ledger: PricingRevisionLedgerPort,
        *,
        policy: RefreshPolicy,
        metrics: ValueMetricsPort,
    ) -> None:
        """Store the ledger port, policy, and metrics sink."""
        self._ledger = ledger
        self._policy = policy
        self._metrics = metrics
        self._lock = asyncio.Lock()
        self._revisions: dict[PricingSubject, dict[str, StoredRevision]] = {}
        self._high_water: dict[PricingSubject, dt.datetime] = {}

    async def load_revisions(
        self,
        binding: EvaluatorPricingBinding,
    ) -> tuple[PricingSnapshot, ...]:
        """Load new revisions for *binding* and return them in selection order."""
        subject = binding.subject
        self._revisions.setdefault(subject, {})
        async with self._lock:
            stored = await self._ledger.revisions(
                subject,
                recorded_after=self._high_water.get(subject),
            )
        self._merge_revisions(subject, stored)
        return self._ordered_revisions(subject)

    async def record_candidate(
        self,
        binding: EvaluatorPricingBinding,
        candidate: PricingSnapshot,
        now: dt.datetime,
    ) -> RefreshOutcome:
        """Record *candidate* under the subject lock unless breaching policy."""
        reverted = False
        try:
            async with (
                self._lock,
                self._ledger.subject_revisions(binding.subject) as revisions,
            ):
                result = await self._record_locked(
                    revisions,
                    binding,
                    candidate,
                    now,
                )
                if not isinstance(result, _RecordedCandidate):
                    return result
                reverted = result.reverted
        except (PricingLedgerUnavailableError, PricingSnapshotIntegrityError) as exc:
            return classify_refresh_failure(exc)
        if reverted:
            self._metrics.increment_counter(
                "pricing_revision_reverted_total",
                labels={"binding": binding.name},
            )
        self._metrics.increment_counter(
            "pricing_discovery_revisions_created_total",
            labels={"binding": binding.name},
        )
        return RefreshOutcome(success=True)

    async def _record_locked(
        self,
        revisions: SubjectRevisions,
        binding: EvaluatorPricingBinding,
        candidate: PricingSnapshot,
        now: dt.datetime,
    ) -> RefreshOutcome | _RecordedCandidate:
        """Apply dedupe, churn limit, and recording under the subject lock."""
        latest = await revisions.latest()
        revision = next_revision(latest, candidate)
        if revision is None:
            return RefreshOutcome(success=True)
        recent = await revisions.count_recent(now - _REVISION_WINDOW)
        if recent >= self._policy.max_revisions_per_day:
            return RefreshOutcome(
                success=True,
                churn_blocked=True,
                category="churn_breaker",
                detail=(
                    f"{recent} effective revisions in the last 24 hours reach "
                    f"limit {self._policy.max_revisions_per_day}"
                ),
            )
        reverted = self._is_reverted(binding.subject, candidate, latest)
        await revisions.record(revision)
        return _RecordedCandidate(reverted=reverted)

    async def archive(self, snapshot: PricingSnapshot) -> SnapshotEnsureOutcome:
        """Ensure *snapshot* is archived under the ledger lock."""
        async with self._lock:
            return await self._ledger.archive(snapshot)

    def _merge_revisions(
        self,
        subject: PricingSubject,
        stored: tuple[StoredRevision, ...],
    ) -> None:
        """Merge incremental reads and advance the subject's high-water mark."""
        known = self._revisions[subject]
        high_water = self._high_water.get(subject)
        for revision in stored:
            known[revision.snapshot.content_hash] = revision
            if high_water is None or revision.recorded_at > high_water:
                high_water = revision.recorded_at
        if high_water is not None:
            self._high_water[subject] = high_water

    def _ordered_revisions(
        self,
        subject: PricingSubject,
    ) -> tuple[PricingSnapshot, ...]:
        """Return a subject's revisions in deterministic selection order."""
        ordered = sorted(
            self._revisions[subject].values(),
            key=lambda revision: (
                revision.snapshot.effective_from is not None,
                (
                    revision.snapshot.effective_from
                    if revision.snapshot.effective_from is not None
                    else _EARLIEST
                ),
                revision.snapshot.retrieved_at,
                revision.snapshot.content_hash,
            ),
        )
        return tuple(revision.snapshot for revision in ordered)

    def _is_reverted(
        self,
        subject: PricingSubject,
        candidate: PricingSnapshot,
        latest: PricingSnapshot | None,
    ) -> bool:
        """Return whether *candidate* matches an older non-latest revision."""
        if latest is None:
            return False
        return any(
            has_same_pricing_content(revision.snapshot, candidate)
            for revision in self._revisions[subject].values()
        )

"""Ledger-backed revision cache and recording for pricing discovery refreshes.

`RevisionLedgerCache` owns the refresher's revision cache, complete-row
reloads, subject-locked recording with dedupe and churn policy, reverted and
duplicate detection, and archival calls. Revision metrics go through the
injected `RefreshObserver`; keeping ledger interactions here lets the refresher
remain a thin scheduler within the repository's file-size limit.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import itertools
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
    from episodic.cost.pricing_discovery_observation import RefreshObserver
    from episodic.cost.pricing_discovery_ports import (
        EvaluatorPricingBinding,
        SubjectRevisions,
    )
    from episodic.cost.pricing_snapshot import PricingSnapshot, PricingSubject
    from episodic.cost.pricing_snapshot_ports import SnapshotEnsureOutcome

    DuplicateKey = tuple[PricingSubject, str]

_EARLIEST = dt.datetime.min.replace(tzinfo=dt.UTC)
_REVISION_WINDOW = dt.timedelta(hours=24)


@dc.dataclass(frozen=True, slots=True)
class LoadedRevisions:
    """Revisions loaded for one binding plus unreported duplicate keys."""

    revisions: tuple[PricingSnapshot, ...]
    duplicate_keys: tuple[DuplicateKey, ...] = ()

    @property
    def duplicate_count(self) -> int:
        """Number of unreported duplicate keys."""
        return len(self.duplicate_keys)


@dc.dataclass(frozen=True, slots=True)
class _RecordedCandidate:
    """Marker for a candidate recorded under the subject lock."""

    reverted: bool = False
    revision: PricingSnapshot | None = None


class RevisionLedgerCache:
    """Cache and record one refresher's discovered pricing revisions."""

    def __init__(
        self,
        ledger: PricingRevisionLedgerPort,
        *,
        policy: RefreshPolicy,
        observer: RefreshObserver,
    ) -> None:
        """Store the ledger port, policy, and observer."""
        self._ledger = ledger
        self._policy = policy
        self._observer = observer
        self._lock = asyncio.Lock()
        self._revisions: dict[PricingSubject, dict[str, PricingSnapshot]] = {}
        self._counted_duplicates: set[tuple[PricingSubject, str]] = set()

    async def refresh_cache(
        self,
        binding: EvaluatorPricingBinding,
    ) -> LoadedRevisions:
        """Refresh the private revision cache for *binding* and return it.

        Merging is append-only for the process lifetime: a revision committed
        earlier stays publishable when a later reload fails or omits it.

        Returns
        -------
        LoadedRevisions
            Ordered revisions known for the binding plus unreported duplicates.
        """
        subject = binding.subject
        self._revisions.setdefault(subject, {})
        async with self._lock:
            stored = await self._ledger.revisions(subject)
        self._merge_revisions(binding, stored)
        ordered = self._ordered_revisions(subject)
        return LoadedRevisions(
            revisions=ordered,
            duplicate_keys=self._duplicate_keys(subject, ordered),
        )

    def mark_duplicates_reported(self, keys: tuple[DuplicateKey, ...]) -> int:
        """Mark duplicate keys reported and return the newly reported count."""
        count = 0
        for key in keys:
            if key in self._counted_duplicates:
                continue
            self._counted_duplicates.add(key)
            count += 1
        return count

    async def record_candidate(
        self,
        binding: EvaluatorPricingBinding,
        candidate: PricingSnapshot,
        now: dt.datetime,
    ) -> RefreshOutcome:
        """Record *candidate* under the subject lock unless breaching policy."""
        result: RefreshOutcome | _RecordedCandidate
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
        except (PricingLedgerUnavailableError, PricingSnapshotIntegrityError) as exc:
            return classify_refresh_failure(exc)
        if not isinstance(result, _RecordedCandidate):
            return result
        self._remember_revision(binding.subject, result.revision)
        if result.reverted:
            self._observer.record_revision_reverted(binding.name)
        self._observer.record_revision_created(binding.name)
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
        return _RecordedCandidate(reverted=reverted, revision=revision)

    async def archive(self, snapshot: PricingSnapshot) -> SnapshotEnsureOutcome:
        """Ensure *snapshot* is archived under the ledger lock."""
        async with self._lock:
            return await self._ledger.archive(snapshot)

    def cached_revisions(
        self,
        binding: EvaluatorPricingBinding,
    ) -> tuple[PricingSnapshot, ...]:
        """Return revisions already known in the cache without reading the ledger."""
        subject = binding.subject
        if subject not in self._revisions:
            return ()
        return self._ordered_revisions(subject)

    def _remember_revision(
        self,
        subject: PricingSubject,
        revision: PricingSnapshot | None,
    ) -> None:
        """Remember one committed revision without waiting for a reload."""
        if revision is not None:
            self._revisions.setdefault(subject, {})[revision.content_hash] = revision

    def _merge_revisions(
        self,
        binding: EvaluatorPricingBinding,
        stored: tuple[StoredRevision, ...],
    ) -> None:
        """Merge a complete read by content hash."""
        known = self._revisions[binding.subject]
        for revision in stored:
            known[revision.snapshot.content_hash] = revision.snapshot

    def _duplicate_keys(
        self,
        subject: PricingSubject,
        ordered: tuple[PricingSnapshot, ...],
    ) -> tuple[DuplicateKey, ...]:
        """Return unreported adjacent same-content duplicate keys."""
        seen = set(self._counted_duplicates)
        keys: list[DuplicateKey] = []
        for previous, current in itertools.pairwise(ordered):
            key = (subject, current.content_hash)
            if key in seen:
                continue
            if has_same_pricing_content(previous, current):
                seen.add(key)
                keys.append(key)
        return tuple(keys)

    def _ordered_revisions(
        self,
        subject: PricingSubject,
    ) -> tuple[PricingSnapshot, ...]:
        """Return a subject's revisions in deterministic selection order."""
        ordered = sorted(
            self._revisions[subject].values(),
            key=lambda snapshot: (
                snapshot.effective_from is not None,
                (
                    snapshot.effective_from
                    if snapshot.effective_from is not None
                    else _EARLIEST
                ),
                snapshot.retrieved_at,
                snapshot.content_hash,
            ),
        )
        return tuple(ordered)

    def _is_reverted(
        self,
        subject: PricingSubject,
        candidate: PricingSnapshot,
        latest: PricingSnapshot | None,
    ) -> bool:
        """Return whether *candidate* matches an older non-latest cached revision."""
        if latest is None:
            return False
        return any(
            has_same_pricing_content(stored, candidate)
            for stored in self._revisions[subject].values()
        )

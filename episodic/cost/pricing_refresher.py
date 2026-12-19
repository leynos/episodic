"""Background refresh of discovered evaluator prices and rate-card archival.

`PricingDiscoveryRefresher` is the single writer of pricing discovery state:
each serialized pass loads stored revisions, discovers configured bindings,
records changed revisions, installs a new immutable view, and archives rate
cards.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import typing as typ

from episodic.cost.discovering_catalogue import (
    BindingState,
    DiscoveringPricingCatalogue,
    PricingCatalogueView,
)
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
    next_binding_state,
    transition_kind,
)
from episodic.cost.pricing_selection import next_revision
from episodic.cost.pricing_snapshot import PricingSnapshot
from episodic.logging import get_logger, log_error, log_info, log_warning

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import random

    from episodic.cost.pricing_discovery import Sla4OaiPricingSource
    from episodic.cost.pricing_discovery_ports import EvaluatorPricingBinding
    from episodic.cost.pricing_snapshot import PricingSubject
    from episodic.observability import ValueMetricsPort

logger = get_logger(__name__)

_EARLIEST = dt.datetime.min.replace(tzinfo=dt.UTC)


class PricingDiscoveryRefresher:
    """Supervise discovery passes and archive rate cards in the background."""

    # pylint: disable-next=too-many-arguments  # Close collaboration with explicitly injected runtime services.
    def __init__(  # ruff: ignore[too-many-arguments]  # Close collaboration with explicitly injected runtime services.
        self,
        catalogue: DiscoveringPricingCatalogue,
        sources: cabc.Iterable[Sla4OaiPricingSource],
        ledger: PricingRevisionLedgerPort,
        *,
        policy: RefreshPolicy,
        metrics: ValueMetricsPort,
        clock: cabc.Callable[[], dt.datetime],
        sleep: cabc.Callable[[float], cabc.Awaitable[None]],
        rng: random.Random,
    ) -> None:
        """Store the catalogue, sources, ledger, policy, and runtime services."""
        self._catalogue = catalogue
        self._sources = {source.binding.name: source for source in sources}
        self._ledger = ledger
        self._policy = policy
        self._metrics = metrics
        self._clock = clock
        self._sleep = sleep
        self._rng = rng
        self._pass_lock = asyncio.Lock()
        self._ledger_lock = asyncio.Lock()
        self._generation = 0
        self._revisions: dict[PricingSubject, dict[str, StoredRevision]] = {
            binding.subject: {} for binding in catalogue.bindings
        }
        self._high_water: dict[PricingSubject, dt.datetime] = {}
        self._states: dict[str, BindingState] = {
            binding.name: BindingState() for binding in catalogue.bindings
        }
        self._archived_hashes: set[str] = set()

    def start(self) -> asyncio.Task[None]:
        """Launch the refresher loop as a supervised background task.

        Returns
        -------
        asyncio.Task[None]
            Running task that the caller must keep referenced until shutdown.
        """
        task = asyncio.create_task(
            self.run_forever(),
            name="pricing-discovery-refresher",
        )
        task.add_done_callback(self._on_task_done)
        return task

    @staticmethod
    def _on_task_done(task: asyncio.Task[None]) -> None:
        """Log an error if the supervised task ever ends except by cancellation."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log_error(
                logger,
                "pricing_discovery_refresher task failed",
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            return
        log_error(logger, "pricing_discovery_refresher task ended")

    async def run_pass(self) -> None:
        """Run one serialized discovery, revision-loading, and archival pass."""
        async with self._pass_lock:
            await self._load_stored_revisions()
            self._install_view()
            if any(
                binding.name in self._sources for binding in self._catalogue.bindings
            ):
                await self._refresh_sources()
                await self._load_stored_revisions()
                self._install_view()
            await self._archive_rate_cards()
        self._observe_heartbeat()

    async def _refresh_sources(self) -> None:
        """Discover all configured bindings concurrently, then record serially."""
        bindings = [
            binding
            for binding in self._catalogue.bindings
            if binding.name in self._sources
        ]
        results = await asyncio.gather(
            *(self._discover(binding) for binding in bindings),
            return_exceptions=True,
        )
        for binding, result in zip(bindings, results, strict=True):
            if isinstance(result, PricingSnapshot):
                outcome = await self._record_candidate(binding, result)
            else:
                outcome = classify_refresh_failure(result)
            self._apply_outcome(binding, outcome)

    async def _discover(self, binding: EvaluatorPricingBinding) -> PricingSnapshot:
        """Run one binding's fetch chain inside its discovery deadline."""
        source = self._sources[binding.name]
        async with asyncio.timeout(self._policy.discovery_timeout_seconds):
            return await source.discover(
                timeout_seconds=self._policy.discovery_timeout_seconds
            )

    async def _record_candidate(
        self,
        binding: EvaluatorPricingBinding,
        candidate: PricingSnapshot,
    ) -> RefreshOutcome:
        """Record one candidate revision under the subject's advisory lock."""
        try:
            async with (
                self._ledger_lock,
                self._ledger.subject_revisions(binding.subject) as revisions,
            ):
                latest = await revisions.latest()
                revision = next_revision(latest, candidate)
                if revision is None:
                    return RefreshOutcome(success=True)
                await revisions.record(revision)
        except (PricingLedgerUnavailableError, PricingSnapshotIntegrityError) as exc:
            return classify_refresh_failure(exc)
        self._metrics.increment_counter(
            "pricing_discovery_revisions_created_total",
            labels={"binding": binding.name},
        )
        return RefreshOutcome(success=True)

    def _apply_outcome(
        self,
        binding: EvaluatorPricingBinding,
        outcome: RefreshOutcome,
    ) -> None:
        """Update one binding's state, emit its metric, and log transitions."""
        current = self._states[binding.name]
        updated = next_binding_state(current, outcome, now=self._clock())
        self._states[binding.name] = updated
        label = (
            "success"
            if outcome.success
            else "transient"
            if outcome.transient
            else "permanent"
        )
        self._metrics.increment_counter(
            "pricing_discovery_refresh_total",
            labels={
                "binding": binding.name,
                "outcome": label,
                "category": outcome.category,
            },
        )
        event = transition_kind(current, updated)
        match event:
            case "fresh":
                log_info(logger, "pricing_discovery binding %s is fresh", binding.name)
            case "stale":
                log_warning(
                    logger,
                    "pricing_discovery binding %s is stale: %s",
                    binding.name,
                    outcome.category,
                )
            case "refused":
                log_error(
                    logger,
                    "pricing_discovery binding %s refused: %s",
                    binding.name,
                    outcome.category,
                )

    def _observe_heartbeat(self) -> None:
        """Emit the pass heartbeat and each fresh binding's success age."""
        self._metrics.increment_counter(
            "pricing_discovery_pass_total",
            labels={"outcome": "completed"},
        )
        for binding in self._catalogue.bindings:
            state = self._states[binding.name]
            if state.last_success_at is None:
                continue
            age = (self._clock() - state.last_success_at).total_seconds()
            self._metrics.observe_value(
                "pricing_discovery_last_success_age_seconds",
                max(0.0, age),
                labels={"binding": binding.name},
            )

    async def run_forever(self) -> None:
        """Refresh until cancelled, supervised against unexpected failures."""
        await self._sleep(self._rng.uniform(0.0, self._policy.start_delay_seconds))
        while True:
            crashed = await self._run_supervised_pass()
            delay = (
                self._policy.crash_backoff_seconds
                if crashed
                else self._policy.refresh_interval_seconds
            )
            await self._sleep(delay)

    async def _run_supervised_pass(self) -> bool:
        """Run one pass, logging and counting an unexpected crash."""
        try:
            await self.run_pass()
        except asyncio.CancelledError:
            raise
        except Exception:  # ruff: ignore[blind-except] - supervision must keep the loop alive.
            log_error(logger, "pricing_discovery pass crashed", exc_info=True)
            self._metrics.increment_counter(
                "pricing_discovery_pass_total",
                labels={"outcome": "crashed"},
            )
            return True
        return False

    async def _load_stored_revisions(self) -> None:
        """Load new revisions for every binding and refresh their states."""
        for binding in self._catalogue.bindings:
            subject = binding.subject
            try:
                stored = await self._ledger_revisions(subject)
            except PricingLedgerUnavailableError:
                log_warning(
                    logger,
                    "pricing_discovery ledger unavailable for binding %s",
                    binding.name,
                )
                continue
            self._merge_revisions(subject, stored)
            current = self._states[binding.name]
            self._states[binding.name] = dc.replace(
                current,
                revisions=self._ordered_revisions(subject),
            )

    async def _ledger_revisions(
        self,
        subject: PricingSubject,
    ) -> tuple[StoredRevision, ...]:
        """Read revisions after the subject's high-water mark under the lock."""
        async with self._ledger_lock:
            return await self._ledger.revisions(
                subject,
                recorded_after=self._high_water.get(subject),
            )

    def _merge_revisions(
        self,
        subject: PricingSubject,
        stored: tuple[StoredRevision, ...],
    ) -> None:
        """Merge incrementally loaded revisions and advance the high-water mark."""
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

    def _install_view(self) -> None:
        """Build and install a new immutable view from current binding states."""
        self._generation += 1
        view = PricingCatalogueView(
            {
                binding.subject: self._states[binding.name]
                for binding in self._catalogue.bindings
            },
            generation=self._generation,
        )
        self._catalogue.install(view)

    async def _archive_rate_cards(self) -> None:
        """Archive every loaded rate card not yet ensured in this process."""
        for snapshot in self._catalogue.loaded_rate_cards:
            if snapshot.content_hash in self._archived_hashes:
                continue
            try:
                async with self._ledger_lock:
                    await self._ledger.archive(snapshot)
            except PricingLedgerUnavailableError:
                # Retry the remaining cards on the next pass; a lock timeout is
                # not a snapshot failure.
                return
            except Exception:  # ruff: ignore[blind-except] - one bad snapshot must not stop the pass.
                log_error(
                    logger,
                    "pricing_snapshot archive failed for %s",
                    snapshot.content_hash,
                    exc_info=True,
                )
                self._metrics.increment_counter(
                    "pricing_snapshot_archive_failures_total",
                    labels={},
                )
                continue
            self._archived_hashes.add(snapshot.content_hash)

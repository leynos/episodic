"""Coordinate background refresh of discovered evaluator prices.

`PricingDiscoveryRefresher` is the single writer of pricing discovery state:
each serialized pass loads stored revisions, discovers configured bindings,
records changed revisions, installs a new immutable view, and delegates
rate-card archival and observation to collaborators. `PricingRefreshObserver`
owns outcome metrics, transition logs, pass health, last-success age, and
staleness alarms; `RateCardArchiver` owns the per-process archive record and
deferred retries.
"""

import asyncio
import dataclasses as dc
import typing as typ

from episodic.cost.discovering_catalogue import (
    BindingState,
    DiscoveringPricingCatalogue,
    PricingCatalogueView,
)
from episodic.cost.pricing_discovery_observation import (
    DISCOVER_OPERATION,
    REFRESH_OPERATION,
    PricingDiscoveryObservation,
    PricingRefreshObserver,
    RefreshObserver,
    RefreshOutcomeObservation,
    RefreshPassObservation,
    StalenessAlarm,
)
from episodic.cost.pricing_discovery_ports import (
    PricingLedgerUnavailableError,
    PricingRevisionLedgerPort,
    PricingSnapshotIntegrityError,
)
from episodic.cost.pricing_refresh_archival import RateCardArchive, RateCardArchiver
from episodic.cost.pricing_refresh_ledger import LoadedRevisions, RevisionLedgerCache
from episodic.cost.pricing_refresh_state import (
    BindingSchedule,
    RefreshContext,
    RefreshOutcome,
    RefreshPolicy,
    advance_binding,
    classify_refresh_failure,
    mark_staleness_alarm,
    staleness_age,
)
from episodic.cost.pricing_snapshot import PricingSnapshot
from episodic.logging import get_logger, log_error, log_warning

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt
    import random

    from episodic.cost.pricing_discovery import Sla4OaiPricingSource
    from episodic.cost.pricing_discovery_ports import EvaluatorPricingBinding
    from episodic.observability import ValueMetricsPort

logger = get_logger(__name__)


@dc.dataclass(frozen=True, slots=True)
class RefreshRuntime:
    """Runtime services and policy injected into the discovery refresher."""

    policy: RefreshPolicy
    metrics: ValueMetricsPort
    clock: cabc.Callable[[], dt.datetime]
    sleep: cabc.Callable[[float], cabc.Awaitable[None]]
    rng: random.Random
    observation: PricingDiscoveryObservation = dc.field(
        default_factory=PricingDiscoveryObservation
    )
    observer: RefreshObserver | None = None
    archiver: RateCardArchive | None = None


@dc.dataclass(frozen=True, slots=True)
class _RevisionLoad:
    """Read-only outcome of loading stored revisions for one pass."""

    loaded: tuple[tuple[EvaluatorPricingBinding, LoadedRevisions], ...]
    unavailable: tuple[EvaluatorPricingBinding, ...]
    integrity: tuple[tuple[EvaluatorPricingBinding, PricingSnapshotIntegrityError], ...]


class PricingDiscoveryRefresher:
    """Supervise discovery passes and delegate observation and archival."""

    def __init__(
        self,
        catalogue: DiscoveringPricingCatalogue,
        sources: cabc.Iterable[Sla4OaiPricingSource],
        ledger: PricingRevisionLedgerPort,
        *,
        runtime: RefreshRuntime,
    ) -> None:
        """Store the catalogue, sources, ledger, and runtime services."""
        self._catalogue = catalogue
        self._sources = {source.binding.name: source for source in sources}
        self._observer = (
            PricingRefreshObserver(runtime.observation)
            if runtime.observer is None
            else runtime.observer
        )
        self._cache = RevisionLedgerCache(
            ledger,
            policy=runtime.policy,
            observer=self._observer,
        )
        self._archiver = (
            RateCardArchiver(catalogue, self._cache, metrics=runtime.metrics)
            if runtime.archiver is None
            else runtime.archiver
        )
        self._policy = runtime.policy
        self._clock = runtime.clock
        self._sleep = runtime.sleep
        self._rng = runtime.rng
        self._observation = runtime.observation
        self._elapsed_seconds: dict[str, float] = {}
        self._pass_lock = asyncio.Lock()
        self._generation = 0
        self._states: dict[str, BindingState] = {
            binding.name: BindingState() for binding in catalogue.bindings
        }
        self._schedules: dict[str, BindingSchedule] = {
            binding.name: BindingSchedule() for binding in catalogue.bindings
        }
        self._started_at = runtime.clock()

    def _refresh_context(self, now: dt.datetime) -> RefreshContext:
        """Build one scheduling context for *now*."""
        return RefreshContext(now, self._policy, self._rng, self._started_at)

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
        observation = self._observation.operation(REFRESH_OPERATION)
        with observation:
            async with self._pass_lock:
                integrity_failed = self._apply_revision_load(
                    await self._load_stored_revisions()
                )
                self._install_view()
                if self._sources and await self._refresh_sources():
                    self._apply_revision_load(
                        await self._load_stored_revisions(skip=integrity_failed)
                    )
                    self._install_view()
                await self._archiver.archive_loaded()
            self._record_pass_observation()
            observation.succeeded("completed")

    async def _refresh_sources(self) -> bool:
        """Discover due bindings concurrently, then record and schedule them."""
        now = self._clock()
        bindings = [
            binding
            for binding in self._catalogue.bindings
            if binding.name in self._sources
            and self._schedules[binding.name].is_due(now)
        ]
        if not bindings:
            return False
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
        return True

    async def _discover(self, binding: EvaluatorPricingBinding) -> PricingSnapshot:
        """Run one binding's fetch chain inside its discovery deadline."""
        source = self._sources[binding.name]
        observation = self._observation.operation(
            DISCOVER_OPERATION, binding=binding.name
        )
        try:
            with observation:
                async with asyncio.timeout(self._policy.discovery_timeout_seconds):
                    snapshot = await source.discover(
                        timeout_seconds=self._policy.discovery_timeout_seconds
                    )
                observation.succeeded("success")
            return snapshot
        finally:
            self._elapsed_seconds[binding.name] = observation.elapsed_seconds

    async def _record_candidate(
        self, binding: EvaluatorPricingBinding, candidate: PricingSnapshot
    ) -> RefreshOutcome:
        """Record one candidate revision through the ledger cache."""
        return await self._cache.record_candidate(binding, candidate, self._clock())

    def _apply_outcome(
        self,
        binding: EvaluatorPricingBinding,
        outcome: RefreshOutcome,
    ) -> None:
        """Update one binding's state and schedule, then report the outcome."""
        current = self._states[binding.name]
        context = self._refresh_context(self._clock())
        previous_schedule = self._schedules[binding.name]
        checked_schedule, alarm_age = mark_staleness_alarm(
            current, previous_schedule, context
        )
        updated, schedule = advance_binding(current, checked_schedule, outcome, context)
        newly_alerted = schedule.staleness_alerted and not (
            previous_schedule.staleness_alerted
        )
        if alarm_age is None and newly_alerted:
            alarm_age = staleness_age(updated, self._started_at, context.now)
        self._states[binding.name] = updated
        self._schedules[binding.name] = schedule
        self._observer.record_outcome(
            RefreshOutcomeObservation(
                binding_name=binding.name,
                previous=current,
                updated=updated,
                outcome=outcome,
                elapsed_seconds=self._elapsed_seconds.pop(binding.name, 0.0),
                retry_attempt=schedule.transient_streak,
                staleness_alarm_age_seconds=alarm_age,
            )
        )

    def _record_pass_observation(self) -> None:
        """Mark crossed stale alarms and record pass health and age."""
        now = self._clock()
        context = self._refresh_context(now)
        alarms: list[StalenessAlarm] = []
        for binding in self._catalogue.bindings:
            name = binding.name
            updated, age = mark_staleness_alarm(
                self._states[name], self._schedules[name], context
            )
            if age is None:
                continue
            self._schedules[name] = updated
            alarms.append(StalenessAlarm(binding_name=name, age_seconds=age))
        snapshot = RefreshPassObservation(
            bindings=self._catalogue.bindings,
            states=self._states,
            now=now,
            staleness_alarms=tuple(alarms),
        )
        self._observer.record_pass(snapshot)

    async def run_forever(self) -> None:
        """Refresh until cancelled, supervised against unexpected failures."""
        await self._sleep(self._rng.uniform(0.0, self._policy.start_delay_seconds))
        while True:
            crashed = await self._run_supervised_pass()
            await self._sleep(self._next_sleep_seconds(crashed=crashed))

    def _next_sleep_seconds(self, *, crashed: bool) -> float:
        """Return the delay until the earliest next attempt or fallback."""
        if crashed:
            return self._policy.crash_backoff_seconds
        earliest: dt.datetime | None = None
        for binding in self._catalogue.bindings:
            if binding.name not in self._sources:
                continue
            instant = self._schedules[binding.name].next_attempt_at
            if instant is None:
                continue
            if earliest is None or instant < earliest:
                earliest = instant
        if earliest is None:
            return self._policy.refresh_interval_seconds
        return max(0.0, (earliest - self._clock()).total_seconds())

    async def _run_supervised_pass(self) -> bool:
        """Run one pass, logging and counting an unexpected crash."""
        try:
            await self.run_pass()
        except asyncio.CancelledError:
            raise
        except Exception:  # ruff: ignore[catch-exception-or-base-exception] - supervision must keep the loop alive.
            log_error(logger, "pricing_discovery pass crashed", exc_info=True)
            self._observer.record_crash()
            return True
        return False

    async def _load_stored_revisions(
        self, *, skip: frozenset[str] = frozenset()
    ) -> _RevisionLoad:
        """Reload non-skipped bindings, refreshing the private cache only."""
        loaded: list[tuple[EvaluatorPricingBinding, LoadedRevisions]] = []
        unavailable: list[EvaluatorPricingBinding] = []
        integrity: list[
            tuple[EvaluatorPricingBinding, PricingSnapshotIntegrityError]
        ] = []
        for binding in self._catalogue.bindings:
            if binding.name in skip:
                continue
            try:
                revisions = await self._cache.load_revisions(binding)
            except PricingLedgerUnavailableError:
                unavailable.append(binding)
                continue
            except PricingSnapshotIntegrityError as exc:
                integrity.append((binding, exc))
                continue
            loaded.append((binding, revisions))
        return _RevisionLoad(
            loaded=tuple(loaded),
            unavailable=tuple(unavailable),
            integrity=tuple(integrity),
        )

    def _apply_revision_load(self, load: _RevisionLoad) -> frozenset[str]:
        """Install loaded revisions and apply due integrity outcomes."""
        for binding in load.unavailable:
            log_warning(
                logger,
                "pricing_discovery ledger unavailable for binding %s",
                binding.name,
            )
        self._install_loaded_revisions(load.loaded)
        self._apply_integrity_failures(load.integrity)
        return frozenset(binding.name for binding, _ in load.integrity)

    def _install_loaded_revisions(
        self,
        loaded: tuple[tuple[EvaluatorPricingBinding, LoadedRevisions], ...],
    ) -> None:
        """Install loaded revisions and report newly counted duplicates."""
        for binding, revisions in loaded:
            current = self._states[binding.name]
            self._states[binding.name] = dc.replace(
                current, revisions=revisions.revisions
            )
            duplicate_count = self._cache.mark_duplicates_reported(
                revisions.duplicate_keys
            )
            if duplicate_count:
                self._observer.record_revision_duplicates(binding.name, duplicate_count)

    def _apply_integrity_failures(
        self,
        integrity: tuple[
            tuple[EvaluatorPricingBinding, PricingSnapshotIntegrityError], ...
        ],
    ) -> None:
        """Apply due integrity outcomes without consuming intervening strikes."""
        now = self._clock()
        for binding, exc in integrity:
            if self._schedules[binding.name].is_due(now):
                self._apply_outcome(binding, classify_refresh_failure(exc))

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

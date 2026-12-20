"""Background refresh of discovered evaluator prices and rate-card archival.

`PricingDiscoveryRefresher` is the single writer of pricing discovery state:
each serialized pass loads stored revisions, discovers configured bindings,
records changed revisions, installs a new immutable view, and archives rate
cards.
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
    RefreshTransition,
    log_refresh_outcome,
)
from episodic.cost.pricing_discovery_ports import (
    BindingStatus,
    PricingLedgerUnavailableError,
    PricingRevisionLedgerPort,
    PricingSnapshotIntegrityError,
)
from episodic.cost.pricing_refresh_ledger import RevisionLedgerCache
from episodic.cost.pricing_refresh_state import (
    BindingSchedule,
    RefreshContext,
    RefreshOutcome,
    RefreshPolicy,
    advance_binding,
    classify_refresh_failure,
    transition_kind,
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


class PricingDiscoveryRefresher:
    """Supervise discovery passes and archive rate cards in the background."""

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
        self._cache = RevisionLedgerCache(
            ledger,
            policy=runtime.policy,
            metrics=runtime.metrics,
        )
        self._policy = runtime.policy
        self._metrics = runtime.metrics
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
        observation = self._observation.operation(REFRESH_OPERATION)
        with observation:
            async with self._pass_lock:
                integrity_failed = await self._load_stored_revisions()
                self._install_view()
                if self._sources and await self._refresh_sources():
                    await self._load_stored_revisions(skip=integrity_failed)
                    self._install_view()
                await self._archive_rate_cards()
            self._observe_heartbeat()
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
            DISCOVER_OPERATION,
            binding=binding.name,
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
        return await self._cache.record_candidate(
            binding,
            candidate,
            self._clock(),
        )

    def _apply_outcome(
        self,
        binding: EvaluatorPricingBinding,
        outcome: RefreshOutcome,
    ) -> None:
        """Update one binding's state, schedule, metrics, and transition log."""
        current = self._states[binding.name]
        context = RefreshContext(self._clock(), self._policy, self._rng)
        updated, schedule = advance_binding(
            current,
            self._schedules[binding.name],
            outcome,
            context,
        )
        self._states[binding.name] = updated
        self._schedules[binding.name] = schedule
        label = (
            "churn"
            if outcome.churn_blocked
            else "success"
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
        log_refresh_outcome(
            logger,
            RefreshTransition(
                binding_name=binding.name,
                event=transition_kind(current, updated),
                outcome=outcome,
                elapsed_seconds=self._elapsed_seconds.pop(binding.name, 0.0),
                retry_attempt=schedule.transient_streak,
            ),
        )

    def _observe_heartbeat(self) -> None:
        """Emit the pass heartbeat, success ages, and staleness alarms."""
        now = self._clock()
        self._metrics.increment_counter(
            "pricing_discovery_pass_total",
            labels={"outcome": "completed"},
        )
        for binding in self._catalogue.bindings:
            state = self._states[binding.name]
            if state.last_success_at is not None:
                age = (now - state.last_success_at).total_seconds()
                self._metrics.observe_value(
                    "pricing_discovery_last_success_age_seconds",
                    max(0.0, age),
                    labels={"binding": binding.name},
                )
            self._check_staleness(binding, now)

    def _check_staleness(
        self, binding: EvaluatorPricingBinding, now: dt.datetime
    ) -> None:
        """Log a stale binding's age error once per stale period."""
        schedule = self._schedules[binding.name]
        state = self._states[binding.name]
        if schedule.staleness_alerted or state.status is not BindingStatus.STALE:
            return
        anchor = state.last_success_at or self._started_at
        age = (now - anchor).total_seconds()
        if age <= self._policy.max_staleness_seconds:
            return
        log_error(
            logger,
            "pricing_discovery binding %s is stale for %.0f seconds",
            binding.name,
            age,
        )
        self._schedules[binding.name] = dc.replace(schedule, staleness_alerted=True)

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
        except Exception:  # ruff: ignore[blind-except] - supervision must keep the loop alive.
            log_error(logger, "pricing_discovery pass crashed", exc_info=True)
            self._metrics.increment_counter(
                "pricing_discovery_pass_total",
                labels={"outcome": "crashed"},
            )
            return True
        return False

    async def _load_stored_revisions(
        self, *, skip: frozenset[str] = frozenset()
    ) -> frozenset[str]:
        """Reload every non-skipped binding, isolating integrity failures."""
        integrity_failed: set[str] = set()
        for binding in self._catalogue.bindings:
            if binding.name in skip:
                continue
            try:
                revisions = await self._cache.load_revisions(binding)
            except PricingLedgerUnavailableError:
                log_warning(
                    logger,
                    "pricing_discovery ledger unavailable for binding %s",
                    binding.name,
                )
                continue
            except PricingSnapshotIntegrityError as exc:
                integrity_failed.add(binding.name)
                self._apply_outcome(binding, classify_refresh_failure(exc))
                continue
            current = self._states[binding.name]
            self._states[binding.name] = dc.replace(
                current,
                revisions=revisions,
            )
        return frozenset(integrity_failed)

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
        pending = tuple(
            snapshot
            for snapshot in self._catalogue.loaded_rate_cards
            if snapshot.content_hash not in self._archived_hashes
        )
        for index, snapshot in enumerate(pending):
            try:
                await self._cache.archive(snapshot)
            except PricingLedgerUnavailableError:
                # Retry the remaining cards on the next pass; a lock timeout is
                # not a snapshot failure.
                log_warning(
                    logger,
                    "pricing_discovery deferred %d rate-card archive(s): "
                    "ledger unavailable",
                    len(pending) - index,
                )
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

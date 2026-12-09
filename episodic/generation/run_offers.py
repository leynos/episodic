"""Process-local launch-offer deduplication, sweeping, and telemetry.

The registry deduplicates offers within one API process, the sweeper bounds its
memory by pruning entries whose runs are claimed or gone, and the observer
records launch outcomes with fixed categories. They stay in one module because
they share one lifecycle: every claim, release and sweep changes the registry's
invariants, and splitting them would scatter those invariants across modules.
The deployment model is one API process at a time; see
:mod:`episodic.generation.episode_run_commands`.
"""

import asyncio
import dataclasses as dc
import typing as typ

from episodic.canonical.domain import GenerationRunStatus
from episodic.logging import get_logger, log_info, log_warning

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.observability import MetricsPort, ValueMetricsPort

type UnitOfWorkFactory = cabc.Callable[[], CanonicalUnitOfWork]

logger = get_logger(__name__)

_LAUNCH_FAILURE_METRIC = "generation_launch_failure_total"
_LAUNCH_RECORD_FAILURE_METRIC = "generation_run_launch_failure_record_total"
_OFFER_REGISTRY_SIZE_METRIC = "generation_run_offer_registry_size"
_OFFER_PRUNED_METRIC = "generation_run_offer_pruned_total"
_OFFER_SWEEP_PENDING_METRIC = "generation_run_offer_sweep_pending"
_MAX_OFFER_ENTRIES = 4096
_OFFER_SWEEP_BATCH = 64


class RunOfferRegistry:
    """Process-local set of runs already offered to the launcher.

    A registry deduplicates only the command-service instances that receive the
    same object. Construct one per API process and inject it into every service
    that should share the guarantee; a separately started process has its own
    registry and no visibility into this one. The supported deployment is a
    single API process, matching the chart's default replica count.

    Entries are insertion-ordered. The owning command service releases an entry
    once the durable run is observed outside ``PENDING``, and prunes entries
    whose runs are already claimed or gone when the registry grows past its
    cap. Each sweep resumes after the previous one's last examined entry, so a
    run of pending entries cannot stop later claimed entries being examined. An
    entry for a still-pending run is never evicted, because its admitted task
    may yet claim the run.
    """

    def __init__(self, *, max_entries: int = _MAX_OFFER_ENTRIES) -> None:
        """Initialize the offer lock, bounded map, capacity, and sweep cursor."""
        self._lock = asyncio.Lock()
        self._offered: dict[uuid.UUID, None] = {}
        self._max_entries = max_entries
        self._sweep_cursor = 0

    async def claim(self, run_id: uuid.UUID) -> bool:
        """Return whether this registry has not already offered the run."""
        async with self._lock:
            if run_id in self._offered:
                return False
            self._offered[run_id] = None
            return True

    def release(self, run_id: uuid.UUID) -> None:
        """Forget an offer whose launch did not complete successfully."""
        self._offered.pop(run_id, None)

    def over_capacity(self) -> bool:
        """Return whether the registry has outgrown its configured cap."""
        return len(self._offered) > self._max_entries

    def size(self) -> int:
        """Return the number of recorded offers."""
        return len(self._offered)

    def is_registered(self, run_id: uuid.UUID) -> bool:
        """Return whether the run currently has a recorded offer."""
        return run_id in self._offered

    def next_sweep(self, count: int) -> tuple[uuid.UUID, ...]:
        """Return up to ``count`` offers after the previous sweep's end.

        The cursor advances by the number of entries examined and wraps at the
        end, so repeated sweeps cover the whole registry even while a prefix of
        entries stays pending.

        Returns
        -------
        tuple[uuid.UUID, ...]
            Up to ``count`` offers beginning at the current sweep cursor.
        """
        entries = tuple(self._offered)
        if not entries:
            self._sweep_cursor = 0
            return ()
        start = self._sweep_cursor % len(entries)
        batch = (entries + entries)[start : start + min(count, len(entries))]
        self._sweep_cursor = start + len(batch)
        return batch


@dc.dataclass(slots=True)
class RunOfferAdmission:
    """Claim, release, and sweep the process-local launch offers."""

    registry: RunOfferRegistry
    sweeper: RunOfferSweeper

    async def claim(self, run_id: uuid.UUID) -> bool:
        """Claim one run, returning False when it is already offered."""
        return await self.registry.claim(run_id)

    async def prune_if_due(self) -> None:
        """Sweep the registry when capacity pressure requires it."""
        await self.sweeper.prune_if_due()


def _observe_value(metrics: MetricsPort, name: str, value: float) -> None:
    """Observe a scalar when the sink implements the value-metrics surface."""
    observe_value = getattr(metrics, "observe_value", None)
    if callable(observe_value):
        typ.cast("ValueMetricsPort", metrics).observe_value(
            name,
            value,
            labels={},
        )


@dc.dataclass(slots=True)
class RunOfferSweeper:
    """Prune offers whose runs are claimed or gone, with bounded telemetry."""

    uow_factory: UnitOfWorkFactory
    offers: RunOfferRegistry
    metrics: MetricsPort
    _was_over_capacity: bool = dc.field(default=False, init=False)

    async def prune_if_due(self) -> None:
        """Record registry pressure, prune, and report recovery in one call."""
        self._observe_pressure()
        if self.offers.over_capacity():
            await self._sweep()
            # The sweep may have freed enough entries; report that recovery
            # now rather than waiting for another prune call that may not come.
            self._observe_pressure()

    def _observe_pressure(self) -> None:
        """Record the current size and any capacity transition."""
        size = self.offers.size()
        _observe_value(self.metrics, _OFFER_REGISTRY_SIZE_METRIC, size)
        over_capacity = self.offers.over_capacity()
        if over_capacity and not self._was_over_capacity:
            log_warning(
                logger,
                "generation_run.offer_registry_over_capacity size=%s",
                size,
            )
        elif not over_capacity and self._was_over_capacity:
            log_info(
                logger,
                "generation_run.offer_registry_recovered size=%s",
                size,
            )
        self._was_over_capacity = over_capacity

    async def _sweep(self) -> None:
        """Release one sweep's eligible offers and record the outcome."""
        candidates = self.offers.next_sweep(_OFFER_SWEEP_BATCH)
        if not candidates:
            return
        pending = 0
        try:
            async with self.uow_factory() as uow:
                for run_id in candidates:
                    run = await uow.generation_runs.get_run(run_id)
                    if run is None:
                        self._release(run_id, "run_missing")
                    elif run.status is not GenerationRunStatus.PENDING:
                        self._release(run_id, "run_not_pending")
                    else:
                        pending += 1
        except BaseException as exc:
            log_warning(
                logger,
                "generation_run.offer_sweep_failed category=%s",
                type(exc).__name__,
            )
            raise
        finally:
            _observe_value(self.metrics, _OFFER_SWEEP_PENDING_METRIC, pending)

    def _release(self, run_id: uuid.UUID, reason: str) -> None:
        """Release one offer and count it under its fixed reason."""
        self.offers.release(run_id)
        self.metrics.increment_counter(
            _OFFER_PRUNED_METRIC,
            labels={"reason": reason},
        )


@dc.dataclass(slots=True)
class LaunchOutcomeObserver:
    """Record launch outcomes with bounded fields and fixed categories."""

    metrics: MetricsPort

    def launch_failed(self, run_id: uuid.UUID, category: str) -> None:
        """Record one failed launch under its original category."""
        self._record(
            run_id,
            category,
            metric=_LAUNCH_FAILURE_METRIC,
            template="generation_run.launch_failed run_id=%s category=%s",
        )

    def recording_failed(self, run_id: uuid.UUID, category: str) -> None:
        """Record an unpersisted failure; the run remains pending."""
        self._record(
            run_id,
            category,
            metric=_LAUNCH_RECORD_FAILURE_METRIC,
            template=(
                "generation_run.failure_record_failed run_id=%s category=%s; "
                "run remains pending"
            ),
        )

    def _record(
        self,
        run_id: uuid.UUID,
        category: str,
        *,
        metric: str,
        template: str,
    ) -> None:
        """Record one launch outcome metric and its bounded log event."""
        self.metrics.increment_counter(metric, labels={"category": category})
        log_warning(logger, template, run_id, category)

    def cancelled(  # ruff: ignore[no-self-use]  # Keeps the observer surface uniform.
        self,
        run_id: uuid.UUID,
    ) -> None:
        """Record one cancelled launch."""
        log_warning(
            logger,
            "generation_run.launch_cancelled run_id=%s",
            run_id,
        )


__all__ = [
    "LaunchOutcomeObserver",
    "RunOfferAdmission",
    "RunOfferRegistry",
    "RunOfferSweeper",
    "UnitOfWorkFactory",
]

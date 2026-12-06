"""Application command for creating, reusing, and scheduling an episode run.

The command owns the ordering between durable creation and launcher admission.
It keeps the launcher dependency out of the HTTP resource and converts launcher
failures into application errors that carry the persisted run identifier.
Launch-offer deduplication is process-local: instances that share an injected
``RunOfferRegistry`` suppress duplicate offers for the same run, while a second
API process has no visibility into that registry. The launcher's execution
claim prevents duplicate execution and the conditional failure write protects a
claimed run, but neither covers an admitted run that is still ``PENDING`` when
another process retries it. The supported topology is therefore one API process
at a time, and the chart enforces it with a ``Recreate`` rollout so a deploy
never overlaps two.
"""

import asyncio
import dataclasses as dc
import typing as typ

from episodic.canonical.domain import GenerationRun, GenerationRunStatus
from episodic.generation.launch_policy import LauncherSchedulingPolicy
from episodic.generation.launcher import (
    GenerationRunAdmissionError,
    GenerationRunLauncher,
)
from episodic.generation.run_creation import (
    EpisodeRunCommand,
    EpisodeRunCreationService,
)
from episodic.generation.run_creation_errors import (
    LauncherUnavailableError,
    RunSchedulingError,
)
from episodic.generation.run_scheduling import launch_pending_run
from episodic.logging import get_logger, log_info, log_warning
from episodic.observability import MetricsPort, NoopMetrics
from episodic.runtime_providers import Clock, UuidFactory, utc_now, uuid7

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

__all__ = [
    "EpisodeRunCommandService",
    "RunCommandDependencies",
    "RunOfferRegistry",
]

type UnitOfWorkFactory = cabc.Callable[[], CanonicalUnitOfWork]

logger = get_logger(__name__)

_LAUNCH_FAILURE_METRIC = "generation_launch_failure_total"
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
        batch = (entries + entries)[start : start + count]
        self._sweep_cursor = start + len(batch)
        return batch


@dc.dataclass(frozen=True, slots=True)
class RunCommandDependencies:
    """Collaborators for one command-service instance.

    Attributes
    ----------
    launcher
        Configured launcher, or ``None`` when scheduling is unavailable.
    clock
        UTC timestamp seam for run and failure timestamps.
    uuid_factory
        Identifier seam for a fresh run.
    offers
        Offer registry shared by services in this process. A fresh registry is
        created when omitted, so only explicitly shared instances deduplicate.
    metrics
        Bounded metrics sink for launch-failure categories.
    """

    launcher: GenerationRunLauncher | None
    clock: Clock = utc_now
    uuid_factory: UuidFactory = uuid7
    offers: RunOfferRegistry | None = None
    metrics: MetricsPort | None = None


class EpisodeRunCommandService:
    """Create or reuse a run, then offer any pending result to the launcher.

    Parameters
    ----------
    uow_factory
        Callable producing a canonical unit of work.
    dependencies
        Launcher, seams, offer registry, and metrics for this service.
    """

    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        *,
        dependencies: RunCommandDependencies,
    ) -> None:
        """Store the scheduling dependencies and creation service."""
        self._uow_factory = uow_factory
        self._launcher = dependencies.launcher
        self._clock = dependencies.clock
        self._offers = (
            RunOfferRegistry() if dependencies.offers is None else dependencies.offers
        )
        self._metrics = (
            NoopMetrics() if dependencies.metrics is None else dependencies.metrics
        )
        self._creation = EpisodeRunCreationService(
            uow_factory,
            clock=dependencies.clock,
            uuid_factory=dependencies.uuid_factory,
            scheduling=LauncherSchedulingPolicy(dependencies.launcher),
        )

    async def create_or_reuse(self, command: EpisodeRunCommand) -> GenerationRun:
        """Return the durable run and schedule it when it is still pending.

        Parameters
        ----------
        command
            Accepted client inputs plus the authenticated actor.

        Returns
        -------
        GenerationRun
            The created or reused run after any launcher admission.

        Raises
        ------
        LauncherUnavailableError
            If a pending run exists but no launcher can schedule it.
        """
        run = await self._creation.create_or_reuse(command)
        if run.status is not GenerationRunStatus.PENDING:
            self._offers.release(run.id)
            return run
        launcher = self._launcher
        if launcher is None:
            raise LauncherUnavailableError(run.episode_id)
        if not await self._offers.claim(run.id):
            log_info(
                logger,
                "generation_run.launch_offer_duplicate run_id=%s",
                run.id,
            )
            return run
        if self._offers.over_capacity():
            try:
                await self._prune_offers()
            except BaseException:
                # Without a completed sweep this run must not stay registered:
                # nothing was admitted for it, and a retained entry would
                # suppress the next retry's offer.
                self._offers.release(run.id)
                raise
        await self._launch(run, launcher)
        return run

    async def _prune_offers(self) -> None:
        """Release the next sweep's offers whose runs can no longer be claimed."""
        candidates = self._offers.next_sweep(_OFFER_SWEEP_BATCH)
        if not candidates:
            return
        async with self._uow_factory() as uow:
            for run_id in candidates:
                run = await uow.generation_runs.get_run(run_id)
                if run is None or run.status is not GenerationRunStatus.PENDING:
                    self._offers.release(run_id)

    async def _launch(
        self,
        run: GenerationRun,
        launcher: GenerationRunLauncher,
    ) -> None:
        """Offer the run once, converting launcher failures to app errors.

        The offer is released on every path that does not complete admission,
        including cancellation while a failure is being recorded. A run whose
        launch was cancelled may therefore be offered again on retry; a
        launcher that already admitted it still owns the execution claim, and
        the conditional failure write cannot terminalize a claimed run.

        Raises
        ------
        RunSchedulingError
            If the launcher rejects or fails to schedule the run.
        asyncio.CancelledError
            If the caller is cancelled while the run is being offered.
        """
        admitted = False
        try:
            await launch_pending_run(
                self._uow_factory,
                run,
                launcher=launcher,
                clock=self._clock,
            )
            admitted = True
        except asyncio.CancelledError:
            log_warning(
                logger,
                "generation_run.launch_cancelled run_id=%s",
                run.id,
            )
            raise
        except GenerationRunAdmissionError as exc:
            self._record_failure(run, "launcher.overloaded")
            raise RunSchedulingError(
                run.id,
                category="launcher.overloaded",
                message=str(exc),
            ) from exc
        except Exception as exc:
            self._record_failure(run, "launcher.scheduling")
            raise RunSchedulingError(
                run.id,
                category="launcher.scheduling",
                message=str(exc),
            ) from exc
        finally:
            if not admitted:
                self._offers.release(run.id)

    def _record_failure(self, run: GenerationRun, category: str) -> None:
        """Emit the bounded failure metric and log for one launch failure."""
        self._metrics.increment_counter(
            _LAUNCH_FAILURE_METRIC,
            labels={"category": category},
        )
        log_warning(
            logger,
            "generation_run.launch_failed run_id=%s category=%s",
            run.id,
            category,
        )

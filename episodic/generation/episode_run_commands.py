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
    LaunchFailureRecordingError,
    RunSchedulingError,
)
from episodic.generation.run_offers import (
    LaunchOutcomeObserver,
    RunOfferAdmission,
    RunOfferRegistry,
    RunOfferSweeper,
    UnitOfWorkFactory,
)
from episodic.generation.run_scheduling import launch_pending_run
from episodic.logging import get_logger, log_info
from episodic.observability import MetricsPort, NoopMetrics
from episodic.runtime_providers import Clock, UuidFactory, utc_now, uuid7

__all__ = [
    "EpisodeRunCommandService",
    "LaunchOutcomeObserver",
    "RunCommandDependencies",
    "RunOfferAdmission",
    "RunOfferRegistry",
    "RunOfferSweeper",
    "UnitOfWorkFactory",
]

logger = get_logger(__name__)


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
        Offer registry shared by services in this process. Callers must supply
        one so two services cannot silently use different registries.
    metrics
        Bounded metrics sink for launch-failure categories.
    admission
        Offer claim, release, and sweep collaborator. One is built from the
        registry, unit-of-work factory, and metrics when omitted.
    sweeper
        Offer-capacity sweeper. One is built from the unit-of-work factory,
        registry, and metrics when omitted.
    observer
        Launch-outcome observer. One is built from the metrics sink when
        omitted.
    """

    launcher: GenerationRunLauncher | None
    offers: RunOfferRegistry
    clock: Clock = utc_now
    uuid_factory: UuidFactory = uuid7
    metrics: MetricsPort | None = None
    admission: RunOfferAdmission | None = None
    sweeper: RunOfferSweeper | None = None
    observer: LaunchOutcomeObserver | None = None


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
        self._metrics = (
            NoopMetrics() if dependencies.metrics is None else dependencies.metrics
        )
        self._sweeper = dependencies.sweeper or RunOfferSweeper(
            uow_factory,
            dependencies.offers,
            self._metrics,
        )
        self._admission = dependencies.admission or RunOfferAdmission(
            dependencies.offers,
            self._sweeper,
        )
        self._observer = dependencies.observer or LaunchOutcomeObserver(self._metrics)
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
            self._admission.registry.release(run.id)
            return run
        launcher = self._launcher
        if launcher is None:
            raise LauncherUnavailableError(run.episode_id)
        if not await self._admission.claim(run.id):
            log_info(
                logger,
                "generation_run.launch_offer_duplicate run_id=%s",
                run.id,
            )
            return run
        try:
            await self._admission.prune_if_due()
        except BaseException:
            # Without a completed sweep this run must not stay registered:
            # nothing was admitted for it, and a retained entry would suppress
            # the next retry's offer.
            self._admission.registry.release(run.id)
            raise
        await self._launch(run, launcher)
        return run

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
        """  # ruff: ignore[docstring-extraneous-exception]  # The failure mapper returns the scheduling error.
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
            self._observer.cancelled(run.id)
            raise
        except Exception as exc:
            raise self._map_launch_failure(run, exc) from exc
        finally:
            if not admitted:
                self._admission.registry.release(run.id)

    def _map_launch_failure(
        self,
        run: GenerationRun,
        exc: Exception,
    ) -> RunSchedulingError:
        """Record one launch failure and map it to the scheduling error."""
        match exc:
            case LaunchFailureRecordingError():
                self._observer.launch_failed(run.id, exc.category)
                self._observer.recording_failed(run.id, exc.category)
                category = "launcher.scheduling"
            case GenerationRunAdmissionError():
                self._observer.launch_failed(run.id, "launcher.overloaded")
                category = "launcher.overloaded"
            case _:
                self._observer.launch_failed(run.id, "launcher.scheduling")
                category = "launcher.scheduling"
        return RunSchedulingError(run.id, category=category, message=str(exc))

"""Application command for creating, reusing, and scheduling an episode run.

The command owns the ordering between durable creation and launcher admission.
It keeps the launcher dependency out of the HTTP resource and converts launcher
failures into application errors that carry the persisted run identifier.
"""

import asyncio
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
from episodic.runtime_providers import Clock, UuidFactory, utc_now, uuid7

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

__all__ = ["EpisodeRunCommandService"]

type UnitOfWorkFactory = cabc.Callable[[], CanonicalUnitOfWork]


class _OfferRegistry:
    """Process-wide set of runs already offered to the launcher."""

    def __init__(self) -> None:
        """Initialize the offer lock and set."""
        self._lock = asyncio.Lock()
        self._offered: set[uuid.UUID] = set()

    async def claim(self, run_id: uuid.UUID) -> bool:
        """Return whether this process has not already offered the run."""
        async with self._lock:
            if run_id in self._offered:
                return False
            self._offered.add(run_id)
            return True

    def release(self, run_id: uuid.UUID) -> None:
        """Forget an offer whose launch failed so a retry can schedule it."""
        if run_id in self._offered:
            self._offered.remove(run_id)


_OFFERS = _OfferRegistry()


class EpisodeRunCommandService:
    """Create or reuse a run, then offer any pending result to the launcher.

    Parameters
    ----------
    uow_factory
        Callable producing a canonical unit of work.
    launcher
        Configured launcher, or ``None`` when scheduling is unavailable.
    clock
        UTC timestamp seam for run and failure timestamps.
    uuid_factory
        Identifier seam for a fresh run.
    """

    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        *,
        launcher: GenerationRunLauncher | None,
        clock: Clock = utc_now,
        uuid_factory: UuidFactory = uuid7,
    ) -> None:
        """Store the scheduling dependency and construct the creation service."""
        self._uow_factory = uow_factory
        self._launcher = launcher
        self._clock = clock
        self._creation = EpisodeRunCreationService(
            uow_factory,
            clock=clock,
            uuid_factory=uuid_factory,
            scheduling=LauncherSchedulingPolicy(launcher),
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
            return run
        launcher = self._launcher
        if launcher is None:
            raise LauncherUnavailableError(run.episode_id)
        if not await _OFFERS.claim(run.id):
            return run
        await self._launch(run, launcher)
        return run

    async def _launch(
        self,
        run: GenerationRun,
        launcher: GenerationRunLauncher,
    ) -> None:
        """Offer the run once, converting launcher failures to app errors.

        Raises
        ------
        RunSchedulingError
            If the launcher rejects or fails to schedule the run.
        """
        try:
            await launch_pending_run(
                self._uow_factory,
                run,
                launcher=launcher,
                clock=self._clock,
            )
        except GenerationRunAdmissionError as exc:
            _OFFERS.release(run.id)
            raise RunSchedulingError(
                run.id,
                category="launcher.overloaded",
                message=str(exc),
            ) from exc
        except Exception as exc:
            _OFFERS.release(run.id)
            raise RunSchedulingError(
                run.id,
                category="launcher.scheduling",
                message=str(exc),
            ) from exc

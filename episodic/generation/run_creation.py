"""Application service for creating and reusing episode generation runs.

An episode regeneration reuses the source bundle pinned by the episode's last
successful run; it never materialises another episode or accepts a source from
the request. HTTP idempotency and durable run reuse are separate contracts:
:func:`episodic.api.source_idempotency.run_idempotent` replays a stored
response for 24 hours, while this module keeps a durable, target-scoped run
key whose reuse is validated against every accepted client input.
"""

import collections.abc as cabc
import dataclasses as dc
import hashlib
import typing as typ

from episodic.canonical.domain import GenerationRun, GenerationRunStatus
from episodic.canonical.domain_enums import IntakeState
from episodic.canonical.generation_quality import QaStatus, QualityMode
from episodic.canonical.generation_run_ports import RunFilters
from episodic.runtime_providers import Clock, UuidFactory, utc_now, uuid7

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.domain_enums import JsonMapping
    from episodic.canonical.domain_episodes import CanonicalEpisode
    from episodic.canonical.domain_ingestion import IngestionJob
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

type UnitOfWorkFactory = cabc.Callable[[], CanonicalUnitOfWork]

#: Operation identity for both the HTTP response record and the durable key.
EPISODE_CREATE_OPERATION = "generation_run.episode_create"
#: Versioned prefix keeps the derived key bounded and recognisable.
_DURABLE_KEY_PREFIX = "generation_run.episode_create.v1:"
#: Server-owned configuration marker; never accepted from a request body.
SCOPE_MARKER_KEY = "_episodic_generation_scope"
_SCOPE_CREATION = "episode_regeneration"


class EpisodeRunCreationError(Exception):
    """Base class for episode regeneration creation failures."""


class EpisodeNotOwnedError(EpisodeRunCreationError):
    """Raised when the episode is absent or records no run for the actor."""

    def __init__(self, episode_id: uuid.UUID) -> None:
        """Record the concealed episode identifier."""
        super().__init__(f"episode is not available: {episode_id}")
        self.episode_id = episode_id


class RunPrerequisiteError(EpisodeRunCreationError):
    """Raised when an owned episode has no usable successful predecessor."""

    def __init__(self, episode_id: uuid.UUID) -> None:
        """Record the episode that cannot be regenerated yet."""
        super().__init__(
            f"episode has no successful generation run to reuse: {episode_id}"
        )
        self.episode_id = episode_id


class RunRequestConflictError(EpisodeRunCreationError):
    """Raised when a durable key is reused with different request meaning."""

    def __init__(self, episode_id: uuid.UUID) -> None:
        """Record the target episode whose durable key collided."""
        super().__init__(f"generation-run request conflicts for episode: {episode_id}")
        self.episode_id = episode_id


@dc.dataclass(frozen=True, slots=True)
class EpisodeRunCommand:
    """Accepted client inputs for one episode regeneration request.

    Attributes
    ----------
    episode_id
        Existing episode to regenerate.
    actor
        Authenticated principal; request bodies cannot supply it.
    idempotency_key
        Raw client key. It is scoped per principal, operation, and episode
        before it reaches durable storage.
    skip_qa_rationale
        Required no-QA rationale retained on the run.
    configuration
        Accepted ``template_id`` and ``prompt_overrides`` values, without any
        server-owned marker.
    budget_snapshot
        Accepted ``budget_hints`` value retained as the run's budget snapshot.
    """

    episode_id: uuid.UUID
    actor: str
    idempotency_key: str
    skip_qa_rationale: str
    configuration: JsonMapping
    budget_snapshot: JsonMapping


def durable_idempotency_key(episode_id: uuid.UUID, raw_key: str) -> str:
    """Derive the bounded durable key for an episode regeneration request.

    Parameters
    ----------
    episode_id
        Target episode, so the same raw key on another episode is a different
        durable request.
    raw_key
        Client-supplied ``Idempotency-Key`` value.

    Returns
    -------
    str
        A versioned prefix plus a SHA-256 digest. The digest has a constant
        length, so the stored key stays well inside the column bound.
    """
    material = "\x1f".join((EPISODE_CREATE_OPERATION, str(episode_id), raw_key))
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
    return f"{_DURABLE_KEY_PREFIX}{digest}"


def is_episode_regeneration_run(run: GenerationRun) -> bool:
    """Return whether a stored run carries the episode-regeneration marker."""
    return _scope_marker(run.configuration) is not None


def client_configuration(configuration: JsonMapping) -> JsonMapping:
    """Return run configuration without server-owned metadata."""
    return {
        key: value for key, value in configuration.items() if key != SCOPE_MARKER_KEY
    }


def _scope_marker(configuration: JsonMapping) -> JsonMapping | None:
    """Return the recognized creation-scope marker, if one is present."""
    raw_marker = configuration.get(SCOPE_MARKER_KEY)
    if not isinstance(raw_marker, dict):
        return None
    marker = typ.cast("JsonMapping", raw_marker)
    if marker.get("creation") != _SCOPE_CREATION:
        return None
    return marker


def _with_scope_marker(
    configuration: JsonMapping,
    episode_id: uuid.UUID,
) -> JsonMapping:
    """Return configuration carrying the server-owned scope and target."""
    return {
        **configuration,
        SCOPE_MARKER_KEY: {
            "creation": _SCOPE_CREATION,
            "episode_id": str(episode_id),
        },
    }


def _source_association_matches(
    job: IngestionJob | None,
    episode_id: uuid.UUID,
    actor: str,
) -> bool:
    """Return whether a stored job can still supply the pinned source.

    Returns
    -------
    bool
        True only when the job exists, is owned by the actor, is ready, and
        still targets the episode being regenerated.
    """
    if job is None or job.owner_principal_id != actor:
        return False
    return (
        job.intake_state is IntakeState.READY_FOR_GENERATION
        and job.target_episode_id == episode_id
    )


class EpisodeRunCreationService:
    """Create or durably reuse an episode regeneration run.

    Parameters
    ----------
    uow_factory
        Callable producing a canonical unit of work. Each call owns one
        transaction.
    clock
        UTC timestamp seam for persisted run timestamps.
    uuid_factory
        Identifier seam for a fresh run.
    """

    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        *,
        clock: Clock = utc_now,
        uuid_factory: UuidFactory = uuid7,
    ) -> None:
        """Store the unit-of-work, timestamp, and identifier seams."""
        self._uow_factory = uow_factory
        self._clock = clock
        self._uuid_factory = uuid_factory

    async def create_or_reuse(self, command: EpisodeRunCommand) -> GenerationRun:
        """Return the durable run for a request, creating it when absent.

        Durable reuse is resolved before fresh-source eligibility, so a retry
        keeps its pinned source even if later runs changed the episode pointer.

        Parameters
        ----------
        command
            Accepted client inputs plus the authenticated actor.

        Returns
        -------
        GenerationRun
            A newly committed run, or the stored run the durable key names.

        Raises
        ------
        EpisodeNotOwnedError
            If the episode is absent or records no run for the actor.
        RunPrerequisiteError
            If the owned episode has no usable successful predecessor.
        RunRequestConflictError
            If the durable key resolves to a semantically different run.
        """  # ruff: ignore[docstring-extraneous-exception]  # Raised by the eligibility and matching helpers.
        durable_key = durable_idempotency_key(
            command.episode_id, command.idempotency_key
        )
        async with self._uow_factory() as uow:
            reused = await uow.generation_runs.get_run_by_idempotency_key(
                command.actor,
                durable_key,
            )
            if reused is not None:
                self._require_matching_request(reused, command)
                return reused
            source_bundle_id = await self._require_eligible_source(uow, command)
            proposed = self._pending_run(command, source_bundle_id)
            stored = await uow.generation_runs.create_run(
                proposed,
                idempotency_key=durable_key,
                idempotency_principal_id=command.actor,
            )
            # A concurrent creator may have won the unique key between the
            # lookup and this insert; the winner must satisfy the same request.
            self._require_matching_request(stored, command)
            await uow.commit()
        return stored

    @staticmethod
    async def _require_eligible_source(
        uow: CanonicalUnitOfWork,
        command: EpisodeRunCommand,
    ) -> uuid.UUID:
        """Return the pinned source bundle for an eligible episode."""
        episode = await _require_owned_episode(uow, command)
        if episode.last_generation_run_id is None:
            raise RunPrerequisiteError(command.episode_id)
        predecessor = await _require_successful_predecessor(
            uow,
            episode.last_generation_run_id,
            command,
        )
        job = await uow.ingestion_jobs.get(predecessor.source_bundle_id)
        if not _source_association_matches(job, episode.id, command.actor):
            raise RunPrerequisiteError(command.episode_id)
        return predecessor.source_bundle_id

    def _pending_run(
        self,
        command: EpisodeRunCommand,
        source_bundle_id: uuid.UUID,
    ) -> GenerationRun:
        """Build a pending run for the accepted request."""
        now = self._clock()
        return GenerationRun(
            id=self._uuid_factory(),
            episode_id=command.episode_id,
            source_bundle_id=source_bundle_id,
            actor=command.actor,
            status=GenerationRunStatus.PENDING,
            current_node=None,
            budget_snapshot=dict(command.budget_snapshot),
            configuration=_with_scope_marker(
                command.configuration,
                command.episode_id,
            ),
            created_at=now,
            updated_at=now,
            started_at=None,
            ended_at=None,
            error_message=None,
            quality_mode=QualityMode.DRAFT_WITHOUT_QA,
            qa_status=QaStatus.SKIPPED,
            skip_qa_rationale=command.skip_qa_rationale,
        )

    @staticmethod
    def _require_matching_request(
        run: GenerationRun,
        command: EpisodeRunCommand,
    ) -> None:
        """Reject a stored run whose meaning differs from the request."""
        matches = (
            _marker_matches(run.configuration, command.episode_id),
            run.episode_id == command.episode_id and run.actor == command.actor,
            _accepted_inputs_match(run, command),
        )
        if not all(matches):
            raise RunRequestConflictError(command.episode_id)


async def _require_owned_episode(
    uow: CanonicalUnitOfWork,
    command: EpisodeRunCommand,
) -> CanonicalEpisode:
    """Return the episode when the actor owns at least one of its runs."""
    episode = await uow.episodes.get(command.episode_id)
    if episode is None:
        raise EpisodeNotOwnedError(command.episode_id)
    owned_runs = await uow.generation_runs.count_runs(
        command.episode_id,
        filters=RunFilters(actor=command.actor),
    )
    if owned_runs == 0:
        raise EpisodeNotOwnedError(command.episode_id)
    return episode


async def _require_successful_predecessor(
    uow: CanonicalUnitOfWork,
    run_id: uuid.UUID,
    command: EpisodeRunCommand,
) -> GenerationRun:
    """Return the actor's successful predecessor run."""
    predecessor = await uow.generation_runs.get_run(run_id)
    if predecessor is None or predecessor.actor != command.actor:
        raise RunPrerequisiteError(command.episode_id)
    if predecessor.status is not GenerationRunStatus.SUCCEEDED:
        raise RunPrerequisiteError(command.episode_id)
    return predecessor


def _marker_matches(configuration: JsonMapping, episode_id: uuid.UUID) -> bool:
    """Return whether the stored scope marker names the same episode."""
    marker = _scope_marker(configuration)
    return marker is not None and marker.get("episode_id") == str(episode_id)


def _accepted_inputs_match(run: GenerationRun, command: EpisodeRunCommand) -> bool:
    """Return whether the run's accepted inputs still match the request."""
    return (
        run.quality_mode is QualityMode.DRAFT_WITHOUT_QA
        and run.skip_qa_rationale == command.skip_qa_rationale
        and client_configuration(run.configuration) == command.configuration
        and run.budget_snapshot == command.budget_snapshot
    )


# pylint: disable-next=too-many-arguments  # Independent failure-reporting inputs.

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
from episodic.canonical.idempotency_service import canonical_json_bytes
from episodic.generation.episode_run_access import require_episode_run_access
from episodic.generation.run_creation_errors import (
    EpisodeNotOwnedError as EpisodeNotOwnedError,
)
from episodic.generation.run_creation_errors import (
    LauncherUnavailableError,
    RunPrerequisiteError,
    RunRequestConflictError,
)
from episodic.generation.run_scope import (
    GenerationScope,
    GenerationScopeKind,
    request_fingerprint,
)
from episodic.runtime_providers import Clock, UuidFactory, utc_now, uuid7

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.domain_enums import JsonMapping
    from episodic.canonical.domain_episodes import CanonicalEpisode
    from episodic.canonical.domain_ingestion import IngestionJob
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.generation.launch_policy import SchedulingPolicy

type UnitOfWorkFactory = cabc.Callable[[], CanonicalUnitOfWork]

#: Operation identity for both the HTTP response record and the durable key.
EPISODE_CREATE_OPERATION = "generation_run.episode_create"
#: Versioned prefix keeps the derived key bounded and recognisable.
_DURABLE_KEY_PREFIX = "generation_run.episode_create.v1:"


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


@dc.dataclass(frozen=True, slots=True)
class PendingRunSpec:
    """Inputs for one newly created pending generation run."""

    run_id: uuid.UUID
    episode_id: uuid.UUID
    source_bundle_id: uuid.UUID
    actor: str
    quality_mode: QualityMode
    skip_qa_rationale: str | None
    configuration: JsonMapping
    budget_snapshot: JsonMapping
    creation_scope: GenerationScope | None


def build_pending_run(spec: PendingRunSpec, *, clock: Clock) -> GenerationRun:
    """Build a pending run with the shared QA-status policy."""
    now = clock()
    return GenerationRun(
        id=spec.run_id,
        episode_id=spec.episode_id,
        source_bundle_id=spec.source_bundle_id,
        actor=spec.actor,
        status=GenerationRunStatus.PENDING,
        current_node=None,
        budget_snapshot=dict(spec.budget_snapshot),
        configuration=dict(spec.configuration),
        creation_scope=spec.creation_scope,
        created_at=now,
        updated_at=now,
        started_at=None,
        ended_at=None,
        error_message=None,
        quality_mode=spec.quality_mode,
        qa_status=(
            QaStatus.PENDING
            if spec.quality_mode is QualityMode.QA_GATED
            else QaStatus.SKIPPED
        ),
        skip_qa_rationale=spec.skip_qa_rationale,
    )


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
    scheduling
        Application policy deciding whether fresh work may be persisted.
    """

    def __init__(
        self,
        uow_factory: UnitOfWorkFactory,
        *,
        clock: Clock = utc_now,
        uuid_factory: UuidFactory = uuid7,
        scheduling: SchedulingPolicy | None = None,
    ) -> None:
        """Store the unit-of-work, timestamp, identifier, and policy seams."""
        self._uow_factory = uow_factory
        self._clock = clock
        self._uuid_factory = uuid_factory
        self._scheduling = scheduling

    async def create_or_reuse(
        self,
        command: EpisodeRunCommand,
    ) -> GenerationRun:
        """Return the durable run for a request, creating it when absent.

        Ownership is checked first in the same transaction, so a caller who
        no longer owns the episode never learns whether a durable run or a
        launcher would otherwise exist. Durable reuse is then resolved before
        fresh-source eligibility, so a retry keeps its pinned source even if
        later runs changed the episode pointer.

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
        LauncherUnavailableError
            If fresh work would be created without a configured launcher.
        """  # ruff: ignore[docstring-extraneous-exception]  # Raised by the eligibility and matching helpers.
        durable_key = durable_idempotency_key(
            command.episode_id, command.idempotency_key
        )
        async with self._uow_factory() as uow:
            episode = await _require_owned_episode(uow, command)
            reused = await uow.generation_runs.get_run_by_idempotency_key(
                command.actor,
                durable_key,
            )
            if reused is not None:
                self._require_matching_request(reused, command)
                return reused
            if self._scheduling is not None and not self._scheduling.can_schedule():
                raise LauncherUnavailableError(command.episode_id)
            source_bundle_id = await self._require_eligible_source(
                uow,
                episode,
                command,
            )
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
        episode: CanonicalEpisode,
        command: EpisodeRunCommand,
    ) -> uuid.UUID:
        """Return the pinned source bundle for an owned eligible episode."""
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
        return build_pending_run(
            PendingRunSpec(
                run_id=self._uuid_factory(),
                episode_id=command.episode_id,
                source_bundle_id=source_bundle_id,
                actor=command.actor,
                quality_mode=QualityMode.DRAFT_WITHOUT_QA,
                skip_qa_rationale=command.skip_qa_rationale,
                configuration=command.configuration,
                budget_snapshot=command.budget_snapshot,
                creation_scope=GenerationScope(
                    episode_id=command.episode_id,
                    fingerprint=request_fingerprint(
                        command.configuration,
                        command.budget_snapshot,
                    ),
                    kind=GenerationScopeKind.EPISODE_REGENERATION,
                ),
            ),
            clock=self._clock,
        )

    @staticmethod
    def _require_matching_request(
        run: GenerationRun,
        command: EpisodeRunCommand,
    ) -> None:
        """Reject a stored run whose meaning differs from the request."""
        matches = (
            _scope_matches(run, command.episode_id),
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
    return await require_episode_run_access(uow, command.episode_id, command.actor)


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


def _scope_matches(run: GenerationRun, episode_id: uuid.UUID) -> bool:
    """Return whether the run's typed scope names the same episode."""
    scope = run.creation_scope
    return (
        scope is not None
        and scope.kind is GenerationScopeKind.EPISODE_REGENERATION
        and scope.episode_id == episode_id
    )


def _accepted_inputs_match(run: GenerationRun, command: EpisodeRunCommand) -> bool:
    """Return whether the run's accepted inputs still match the request.

    JSON values are compared through their canonical encodings, not Python
    equality: Python treats ``True`` and ``1`` (and ``1`` and ``1.0``) as equal,
    which would let a changed retry reuse a run whose request meaning differs.

    Returns
    -------
    bool
        True only when every accepted input still has the same canonical JSON
        meaning.
    """
    scope = run.creation_scope
    fingerprint = None if scope is None else scope.fingerprint
    if fingerprint is not None:
        return (
            run.quality_mode is QualityMode.DRAFT_WITHOUT_QA
            and run.skip_qa_rationale == command.skip_qa_rationale
            and fingerprint
            == request_fingerprint(
                command.configuration,
                command.budget_snapshot,
            )
        )
    # Runs created before the fingerprint existed fall back to comparing the
    # stored values, which JSONB may already have normalized.
    return (
        run.quality_mode is QualityMode.DRAFT_WITHOUT_QA
        and run.skip_qa_rationale == command.skip_qa_rationale
        and canonical_json_bytes(run.configuration)
        == canonical_json_bytes(command.configuration)
        and canonical_json_bytes(run.budget_snapshot)
        == canonical_json_bytes(command.budget_snapshot)
    )


# pylint: disable-next=too-many-arguments  # Independent failure-reporting inputs.

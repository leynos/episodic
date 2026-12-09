"""Application-policy tests for episode regeneration with fake ports.

The tests isolate durable reuse, eligibility, conflict, and launcher
availability rules from HTTP parsing and from the SQL adapter.
"""

import dataclasses as dc
import datetime as dt
import typing as typ
import uuid

import pytest

from episodic.canonical.adapters.generation_runs import InMemoryGenerationRunStore
from episodic.canonical.domain import (
    ApprovalState,
    CanonicalEpisode,
    EpisodeStatus,
    GenerationRun,
    GenerationRunStatus,
    IngestionJob,
    IngestionStatus,
    IntakeState,
)
from episodic.canonical.generation_quality import QaStatus, QualityMode
from episodic.canonical.generation_run_ports import NO_RUN_FILTERS, RunFilters
from episodic.generation.run_creation import (
    EpisodeNotOwnedError,
    EpisodeRunCommand,
    EpisodeRunCreationService,
    RunPrerequisiteError,
    RunRequestConflictError,
    durable_idempotency_key,
)
from episodic.generation.run_scope import is_episode_regeneration_run

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.generation.launch_policy import SchedulingPolicy

NOW = dt.datetime(2026, 8, 3, 8, 0, tzinfo=dt.UTC)
_ACTOR = "principal-a"


class _Identified(typ.Protocol):
    """Describe a record the fake repository can index."""

    id: uuid.UUID


class _Lookup[RecordT: _Identified]:
    """Serve records from a dictionary as an async repository."""

    def __init__(self, records: cabc.Iterable[RecordT]) -> None:
        """Index the records by their identifier."""
        self._records = {record.id: record for record in records}

    async def get(self, record_id: uuid.UUID) -> RecordT | None:
        """Return one record when it exists."""
        if record_id not in self._records:
            return None
        return self._records[record_id]


@dc.dataclass(slots=True)
class _FakeUnitOfWork:
    """Provide the ports the creation service reads, without a database."""

    generation_runs: InMemoryGenerationRunStore
    episodes: _Lookup[CanonicalEpisode]
    ingestion_jobs: _Lookup[IngestionJob]

    async def __aenter__(self) -> _FakeUnitOfWork:
        """Enter the fake transaction scope."""
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Leave the fake transaction scope."""

    async def commit(self) -> None:
        """Accept a commit; the reference adapter already applied the writes."""

    async def rollback(self) -> None:
        """Accept a rollback request."""


class _UnavailableScheduling:
    """Refuse fresh work as an unconfigured launcher would."""

    def can_schedule(self) -> bool:
        """Return False so scheduling is unavailable."""
        return False


class _LostOwnershipStore(InMemoryGenerationRunStore):
    """Expose a keyed run while reporting no runs owned by the actor."""

    async def count_runs(
        self,
        episode_id: uuid.UUID,
        *,
        filters: RunFilters = NO_RUN_FILTERS,
    ) -> int:
        """Return zero even when the keyed run exists for the episode."""
        _ = (episode_id, filters)
        return 0


def _episode(episode_id: uuid.UUID, run_id: uuid.UUID | None) -> CanonicalEpisode:
    """Return an episode pointing at its last successful run."""
    return CanonicalEpisode(
        id=episode_id,
        series_profile_id=uuid.uuid7(),
        tei_header_id=uuid.uuid7(),
        title="Fake episode",
        tei_xml="<TEI/>",
        status=EpisodeStatus.DRAFT,
        approval_state=ApprovalState.DRAFT,
        created_at=NOW,
        updated_at=NOW,
        last_generation_run_id=run_id,
    )


def _job(
    job_id: uuid.UUID,
    episode_id: uuid.UUID,
    *,
    owner: str = _ACTOR,
) -> IngestionJob:
    """Return a ready ingestion job owned by the actor."""
    return IngestionJob(
        id=job_id,
        series_profile_id=uuid.uuid7(),
        target_episode_id=episode_id,
        status=IngestionStatus.COMPLETED,
        requested_at=NOW,
        started_at=NOW,
        completed_at=NOW,
        error_message=None,
        created_at=NOW,
        updated_at=NOW,
        intake_state=IntakeState.READY_FOR_GENERATION,
        owner_principal_id=owner,
    )


def _predecessor(
    run_id: uuid.UUID,
    episode_id: uuid.UUID,
    job_id: uuid.UUID,
    *,
    status: GenerationRunStatus = GenerationRunStatus.SUCCEEDED,
) -> GenerationRun:
    """Return a predecessor run for the seeded episode."""
    return GenerationRun(
        id=run_id,
        episode_id=episode_id,
        source_bundle_id=job_id,
        actor=_ACTOR,
        status=status,
        current_node=None,
        budget_snapshot={},
        configuration={},
        created_at=NOW,
        updated_at=NOW,
        started_at=NOW,
        ended_at=NOW if status.is_terminal() else None,
        error_message=None,
        quality_mode=QualityMode.DRAFT_WITHOUT_QA,
        qa_status=QaStatus.SKIPPED,
        skip_qa_rationale="Fake predecessor.",
    )


async def _service_and_command(
    *,
    predecessor_status: GenerationRunStatus = GenerationRunStatus.SUCCEEDED,
    job_owner: str = _ACTOR,
    scheduling: SchedulingPolicy | None = None,
) -> tuple[
    EpisodeRunCreationService,
    EpisodeRunCommand,
    uuid.UUID,
    InMemoryGenerationRunStore,
]:
    """Build a service over faithful fakes and the command under test."""
    episode_id = uuid.uuid7()
    run_id = uuid.uuid7()
    job_id = uuid.uuid7()
    store = InMemoryGenerationRunStore(time_provider=lambda: NOW)
    predecessor = _predecessor(
        run_id,
        episode_id,
        job_id,
        status=predecessor_status,
    )
    await store.create_run(predecessor)
    uow = _FakeUnitOfWork(
        generation_runs=store,
        episodes=_Lookup([
            _episode(
                episode_id,
                run_id if predecessor_status.is_terminal() else None,
            )
        ]),
        ingestion_jobs=_Lookup([_job(job_id, episode_id, owner=job_owner)]),
    )
    service = EpisodeRunCreationService(
        lambda: typ.cast("typ.Any", uow),
        clock=lambda: NOW,
        uuid_factory=uuid.uuid7,
        scheduling=scheduling,
    )
    command = EpisodeRunCommand(
        episode_id=episode_id,
        actor=_ACTOR,
        idempotency_key="policy-key",
        skip_qa_rationale="Policy rationale.",
        configuration={"prompt_overrides": {"tone": "dry"}},
        budget_snapshot={"max_tokens": 500},
    )
    return service, command, job_id, store


@pytest.mark.asyncio
async def test_service_creates_a_marked_pending_run_on_the_pinned_source() -> None:
    """The application service owns eligibility, the marker, and the source."""
    service, command, job_id, _ = await _service_and_command()

    run = await service.create_or_reuse(command)

    assert run.status is GenerationRunStatus.PENDING, run.status
    assert run.episode_id == command.episode_id, run.episode_id
    assert run.source_bundle_id == job_id, run.source_bundle_id
    assert run.actor == _ACTOR, run.actor
    assert run.quality_mode is QualityMode.DRAFT_WITHOUT_QA, run.quality_mode
    assert run.configuration["prompt_overrides"] == {"tone": "dry"}, "unexpected value"
    assert is_episode_regeneration_run(run), is_episode_regeneration_run(run)


@pytest.mark.asyncio
async def test_service_reuses_the_stored_run_for_identical_meaning() -> None:
    """A durable retry returns the first run without creating another."""
    service, command, _, _ = await _service_and_command()

    first = await service.create_or_reuse(command)
    second = await service.create_or_reuse(command)

    assert second.id == first.id, second.id


@pytest.mark.asyncio
async def test_service_rejects_reuse_with_different_meaning() -> None:
    """A durable key reused with another rationale is a conflict."""
    service, command, _, _ = await _service_and_command()
    await service.create_or_reuse(command)

    changed = dc.replace(command, skip_qa_rationale="Changed rationale.")
    with pytest.raises(RunRequestConflictError):
        await service.create_or_reuse(changed)


@pytest.mark.asyncio
async def test_service_conceals_an_episode_with_no_owned_runs() -> None:
    """Ownership is required before a missing predecessor is considered."""
    service, command, _, store = await _service_and_command()
    before = await store.list_runs(command.episode_id)
    foreign = dc.replace(command, actor="principal-b", idempotency_key="other")

    with pytest.raises(EpisodeNotOwnedError):
        await service.create_or_reuse(foreign)

    assert await store.list_runs(command.episode_id) == before, (
        "a refused command must not persist a run"
    )


@pytest.mark.asyncio
async def test_service_checks_ownership_before_durable_reuse() -> None:
    """A lost ownership check is not masked by a keyed run or a conflict."""
    episode_id = uuid.uuid7()
    job_id = uuid.uuid7()
    store = _LostOwnershipStore(time_provider=lambda: NOW)
    keyed = dc.replace(
        _predecessor(uuid.uuid7(), episode_id, job_id),
        skip_qa_rationale="Different rationale.",
    )
    await store.create_run(
        keyed,
        idempotency_key=durable_idempotency_key(episode_id, "policy-key"),
        idempotency_principal_id=_ACTOR,
    )
    uow = _FakeUnitOfWork(
        generation_runs=store,
        episodes=_Lookup([_episode(episode_id, None)]),
        ingestion_jobs=_Lookup([_job(job_id, episode_id)]),
    )
    service = EpisodeRunCreationService(
        lambda: typ.cast("typ.Any", uow),
        clock=lambda: NOW,
        uuid_factory=uuid.uuid7,
    )
    command = EpisodeRunCommand(
        episode_id=episode_id,
        actor=_ACTOR,
        idempotency_key="policy-key",
        skip_qa_rationale="Policy rationale.",
        configuration={"prompt_overrides": {"tone": "dry"}},
        budget_snapshot={"max_tokens": 500},
    )

    with pytest.raises(EpisodeNotOwnedError):
        await service.create_or_reuse(command)


@pytest.mark.asyncio
async def test_service_checks_ownership_before_launcher_availability() -> None:
    """An ownership failure wins over an unavailable launcher."""
    service, command, _, _ = await _service_and_command(
        scheduling=_UnavailableScheduling(),
    )
    foreign = dc.replace(command, actor="principal-b", idempotency_key="other")

    with pytest.raises(EpisodeNotOwnedError):
        await service.create_or_reuse(foreign)


@pytest.mark.asyncio
async def test_service_requires_a_successful_predecessor() -> None:
    """A pending-only predecessor is a prerequisite conflict."""
    service, command, _, _ = await _service_and_command(
        predecessor_status=GenerationRunStatus.PENDING,
    )

    with pytest.raises(RunPrerequisiteError):
        await service.create_or_reuse(command)

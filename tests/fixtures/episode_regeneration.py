"""Seed an episode that can be regenerated through the REST API.

The no-QA launcher never creates review checkpoints, and an episode only
becomes regenerable after a successful draft persisted its last-run pointer.
Tests seed that state through the real domain ports rather than inventing
production producers.
"""

import dataclasses as dc
import datetime as dt
import typing as typ
import uuid

from episodic.canonical.domain import (
    ApprovalState,
    CanonicalEpisode,
    EpisodeStatus,
    EpisodeTeiUpdate,
    GenerationRun,
    GenerationRunStatus,
    IngestionJob,
    IngestionStatus,
    IntakeState,
    SeriesProfile,
    TeiHeader,
)
from episodic.canonical.generation_quality import QaStatus, QualityMode
from episodic.canonical.storage import SqlAlchemyUnitOfWork

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

NOW = dt.datetime(2026, 8, 1, 12, 0, tzinfo=dt.UTC)


@dc.dataclass(frozen=True, slots=True)
class RegenerableEpisodeOptions:
    """Optional stored-state variations for one seeded episode.

    Attributes
    ----------
    actor
        Principal that owns the predecessor run.
    job_owner
        Ingestion-job owner; defaults to ``actor``.
    intake_state
        Source-intake state recorded on the job.
    target_is_episode
        Whether the job targets the seeded episode; ``False`` seeds a job that
        survived from an earlier association.
    predecessor_status
        Lifecycle state of the seeded predecessor run.
    """

    actor: str = "principal-a"
    job_owner: str | None = None
    intake_state: IntakeState = IntakeState.READY_FOR_GENERATION
    target_is_episode: bool = True
    predecessor_status: GenerationRunStatus = GenerationRunStatus.SUCCEEDED


@dc.dataclass(frozen=True, slots=True)
class RegenerableEpisode:
    """Identifiers of a seeded episode and its pinned source.

    Attributes
    ----------
    episode_id
        Existing canonical episode.
    source_bundle_id
        Ingestion job whose sources the regeneration must reuse.
    predecessor_run_id
        Run recorded as the episode's last successful generation.
    actor
        Principal that owns the episode's runs.
    """

    episode_id: uuid.UUID
    source_bundle_id: uuid.UUID
    predecessor_run_id: uuid.UUID
    actor: str


def _series_and_episode(
    episode_id: uuid.UUID,
) -> tuple[SeriesProfile, TeiHeader, CanonicalEpisode]:
    """Return an episode and the series and header rows it references."""
    series = SeriesProfile(
        id=uuid.uuid7(),
        slug=f"regeneration-{episode_id.hex}",
        title="Regeneration test series",
        description=None,
        configuration={},
        guardrails={},
        created_at=NOW,
        updated_at=NOW,
    )
    header = TeiHeader(
        id=uuid.uuid7(),
        title="Regeneration test episode",
        payload={},
        raw_xml="<TEI/>",
        created_at=NOW,
        updated_at=NOW,
    )
    episode = CanonicalEpisode(
        id=episode_id,
        series_profile_id=series.id,
        tei_header_id=header.id,
        title=header.title,
        tei_xml=header.raw_xml,
        status=EpisodeStatus.DRAFT,
        approval_state=ApprovalState.DRAFT,
        created_at=NOW,
        updated_at=NOW,
    )
    return series, header, episode


def _predecessor_run(
    *,
    episode_id: uuid.UUID,
    source_bundle_id: uuid.UUID,
    actor: str,
    status: GenerationRunStatus,
) -> GenerationRun:
    """Return the predecessor run recorded for the episode."""
    return GenerationRun(
        id=uuid.uuid7(),
        episode_id=episode_id,
        source_bundle_id=source_bundle_id,
        actor=actor,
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
        skip_qa_rationale="Seeded regeneration predecessor.",
    )


async def seed_regenerable_episode(
    session_factory: async_sessionmaker[AsyncSession],
    options: RegenerableEpisodeOptions | None = None,
) -> RegenerableEpisode:
    """Persist an episode, its owned job, and its predecessor run.

    Parameters
    ----------
    session_factory
        Async session factory bound to the migrated test database.
    options
        Stored-state variations; defaults describe a regenerable episode.

    Returns
    -------
    RegenerableEpisode
        Identifiers the REST tests need to address the seeded state.
    """
    options = options or RegenerableEpisodeOptions()
    episode_id = uuid.uuid7()
    series, header, episode = _series_and_episode(episode_id)
    await _persist_episode(session_factory, series, header, episode)
    job, run = await _persist_job_and_run(session_factory, episode_id, series, options)
    if options.predecessor_status is GenerationRunStatus.SUCCEEDED:
        await _point_episode_at_run(session_factory, episode_id, header, run)
    return RegenerableEpisode(
        episode_id=episode_id,
        source_bundle_id=job.id,
        predecessor_run_id=run.id,
        actor=options.actor,
    )


async def _persist_episode(
    session_factory: async_sessionmaker[AsyncSession],
    series: SeriesProfile,
    header: TeiHeader,
    episode: CanonicalEpisode,
) -> None:
    """Commit the series, header, and episode rows in dependency order."""
    # Raw foreign keys do not order mapper flushes; commit the referenced rows
    # before the episode that names them.
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.series_profiles.add(series)
        await uow.tei_headers.add(header)
        await uow.commit()
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.episodes.add(episode)
        await uow.commit()


async def _persist_job_and_run(
    session_factory: async_sessionmaker[AsyncSession],
    episode_id: uuid.UUID,
    series: SeriesProfile,
    options: RegenerableEpisodeOptions,
) -> tuple[IngestionJob, GenerationRun]:
    """Commit the owned ingestion job and the predecessor run."""
    job = IngestionJob(
        id=uuid.uuid7(),
        series_profile_id=series.id,
        target_episode_id=episode_id if options.target_is_episode else None,
        status=IngestionStatus.COMPLETED,
        requested_at=NOW,
        started_at=NOW,
        completed_at=NOW,
        error_message=None,
        created_at=NOW,
        updated_at=NOW,
        intake_state=options.intake_state,
        owner_principal_id=options.job_owner or options.actor,
    )
    run = _predecessor_run(
        episode_id=episode_id,
        source_bundle_id=job.id,
        actor=options.actor,
        status=options.predecessor_status,
    )
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.ingestion_jobs.add(job)
        await uow.commit()
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.generation_runs.create_run(run)
        await uow.commit()
    return job, run


async def _point_episode_at_run(
    session_factory: async_sessionmaker[AsyncSession],
    episode_id: uuid.UUID,
    header: TeiHeader,
    run: GenerationRun,
) -> None:
    """Record the successful run as the episode's last-run pointer."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.episodes.update(
            episode_id,
            update=EpisodeTeiUpdate(
                tei_xml=header.raw_xml,
                qa_status=QaStatus.SKIPPED,
                last_generation_run_id=run.id,
                expected_revision=1,
                updated_at=NOW,
            ),
        )
        await uow.commit()


async def add_later_success(
    session_factory: async_sessionmaker[AsyncSession],
    seeded: RegenerableEpisode,
) -> uuid.UUID:
    """Record a later successful run and repoint the episode at it.

    Returns
    -------
    uuid.UUID
        The new source bundle the episode now points at, differing from the
        original so a pinned-source assertion is decisive.
    """
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        episode = await uow.episodes.get(seeded.episode_id)
        assert episode is not None, "seeded episode must still exist"
        revision = episode.tei_revision
        series_profile_id = episode.series_profile_id
    job = IngestionJob(
        id=uuid.uuid7(),
        series_profile_id=series_profile_id,
        target_episode_id=seeded.episode_id,
        status=IngestionStatus.COMPLETED,
        requested_at=NOW,
        started_at=NOW,
        completed_at=NOW,
        error_message=None,
        created_at=NOW,
        updated_at=NOW,
        intake_state=IntakeState.READY_FOR_GENERATION,
        owner_principal_id=seeded.actor,
    )
    run = _predecessor_run(
        episode_id=seeded.episode_id,
        source_bundle_id=job.id,
        actor=seeded.actor,
        status=GenerationRunStatus.SUCCEEDED,
    )
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.ingestion_jobs.add(job)
        await uow.commit()
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.generation_runs.create_run(run)
        await uow.commit()
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.episodes.update(
            seeded.episode_id,
            update=EpisodeTeiUpdate(
                tei_xml="<TEI/>",
                qa_status=QaStatus.SKIPPED,
                last_generation_run_id=run.id,
                expected_revision=revision,
                updated_at=NOW,
            ),
        )
        await uow.commit()
    return job.id

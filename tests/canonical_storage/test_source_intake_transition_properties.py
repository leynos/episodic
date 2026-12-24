"""Tests for at-most-once source-intake storage transitions.

Racing transactions must advance an ``awaiting_sources`` job to
``ready_for_generation`` exactly once. The PostgreSQL properties are skipped
when ``EPISODIC_TEST_POSTGRES_DSN`` is unset, and fail if it names a database
not ending in ``_test``. The sequential repeat test uses the default py-pglite
``session_factory`` and needs no DSN, but is skipped under
``EPISODIC_TEST_DB=sqlite``. Attachments reach the transition through
``episodic.canonical.source_intake_service`` (see ADR 015).
"""

import asyncio
import datetime as dt
import uuid
from unittest import mock

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker  # ruff: ignore[typing-only-third-party-import] - Hypothesis evaluates annotations during collection.

from episodic.canonical.domain import (
    IngestionJob,
    IngestionStatus,
    IntakeState,
    SeriesProfile,
)
from episodic.canonical.ingestion_sources import AttachmentKind
from episodic.canonical.pagination import Pagination
from episodic.canonical.source_intake_service import (
    attach_source_to_ingestion_job,
    list_ingestion_job_sources,
)
from episodic.canonical.source_intake_types import AttachSourceRequest
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from tests.canonical_storage._postgres_claim_race_support import postgres_factory

__all__ = ["postgres_factory"]


@pytest.mark.asyncio
@pytest.mark.hypothesis
@given(contenders=st.integers(min_value=2, max_value=5))
@settings(
    deadline=None,
    max_examples=10,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
async def test_ingestion_job_transition_is_concurrently_at_most_once_property(
    postgres_factory: async_sessionmaker[AsyncSession],
    contenders: int,
) -> None:
    """Exactly one PostgreSQL transaction can advance an awaiting job."""
    job = await _seed_awaiting_job(postgres_factory)

    barrier = asyncio.Barrier(contenders)
    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        tasks = [
            group.create_task(_transition(postgres_factory, job.id, barrier))
            for _ in range(contenders)
        ]
    assert sum(task.result() for task in tasks) == 1, (
        "exactly one contender should report a successful transition"
    )

    async with SqlAlchemyUnitOfWork(postgres_factory) as uow:
        fetched = await uow.ingestion_jobs.get(job.id)

    assert fetched is not None, "the job must remain visible after the race"
    assert fetched.intake_state is IntakeState.READY_FOR_GENERATION, (
        fetched.intake_state
    )


@pytest.mark.asyncio
@pytest.mark.hypothesis
@given(attachments=st.integers(min_value=2, max_value=5))
@settings(
    deadline=None,
    max_examples=10,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
async def test_concurrent_attachments_transition_the_job_once_property(
    postgres_factory: async_sessionmaker[AsyncSession],
    attachments: int,
) -> None:
    """Every racing attachment persists, but only one advances the job."""
    job = await _seed_awaiting_job(postgres_factory)
    barrier = asyncio.Barrier(attachments)
    async with asyncio.timeout(10), asyncio.TaskGroup() as group:
        tasks = [
            group.create_task(_attach(postgres_factory, job.id, barrier))
            for _ in range(attachments)
        ]

    async with SqlAlchemyUnitOfWork(postgres_factory) as uow:
        page = await list_ingestion_job_sources(uow, job.id, Pagination(20, 0))
        fetched = await uow.ingestion_jobs.get(job.id)

    assert sum(changed for _, changed in (task.result() for task in tasks)) == 1, (
        "exactly one attachment should advance the job"
    )
    assert {item.id for item in page.items} == {task.result()[0] for task in tasks}, (
        "every attachment must persist"
    )
    assert fetched is not None, "the job must remain visible"
    assert fetched.intake_state is IntakeState.READY_FOR_GENERATION, (
        fetched.intake_state
    )


@pytest.mark.asyncio
async def test_repeated_ingestion_job_transition_succeeds_only_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Later units of work cannot advance an already advanced job."""
    job = await _seed_awaiting_job(session_factory)

    results: list[bool] = []
    for _ in range(3):
        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            results.append(
                await uow.ingestion_jobs.transition_intake_state(
                    job.id,
                    from_state=IntakeState.AWAITING_SOURCES,
                    to_state=IntakeState.READY_FOR_GENERATION,
                )
            )
            await uow.commit()

    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        fetched = await uow.ingestion_jobs.get(job.id)

    assert results == [True, False, False], results
    assert fetched is not None, "the job must remain visible"
    assert fetched.intake_state is IntakeState.READY_FOR_GENERATION, (
        fetched.intake_state
    )


async def _seed_awaiting_job(
    factory: async_sessionmaker[AsyncSession],
) -> IngestionJob:
    """Persist and return one awaiting-sources job with its series profile."""
    series = _make_series_profile()
    job = _make_ingestion_job(series.id)
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await uow.series_profiles.add(series)
        await uow.flush()
        await uow.ingestion_jobs.add(job)
        await uow.commit()
    return job


async def _transition(
    factory: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    barrier: asyncio.Barrier,
) -> bool:
    """Attempt one conditional update after every contender reads the job."""
    async with SqlAlchemyUnitOfWork(factory) as uow:
        # Reading first ensures every contender has its own active transaction
        # and has seen the starting state before any contender can update it.
        job = await uow.ingestion_jobs.get(job_id)
        assert job is not None, "the seeded job must be visible"
        assert job.intake_state is IntakeState.AWAITING_SOURCES, job.intake_state
        await barrier.wait()
        transitioned = await uow.ingestion_jobs.transition_intake_state(
            job_id,
            from_state=IntakeState.AWAITING_SOURCES,
            to_state=IntakeState.READY_FOR_GENERATION,
        )
        await uow.commit()
        return transitioned


async def _attach(
    factory: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    barrier: asyncio.Barrier,
) -> tuple[uuid.UUID, bool]:
    """Attach a source, returning its id and whether it advanced the job."""
    changes: list[bool] = []
    async with SqlAlchemyUnitOfWork(factory) as uow:
        transition = uow.ingestion_jobs.transition_intake_state

        async def race(
            job_id: uuid.UUID, *, from_state: IntakeState, to_state: IntakeState
        ) -> bool:
            """Update only once every contender has read the job and added a source."""
            await barrier.wait()
            changed = await transition(job_id, from_state=from_state, to_state=to_state)
            changes.append(changed)
            return changed

        with mock.patch.object(uow.ingestion_jobs, "transition_intake_state", race):
            source = await attach_source_to_ingestion_job(
                uow,
                AttachSourceRequest(
                    ingestion_job_id=job_id,
                    attachment_kind=AttachmentKind.SOURCE_URI,
                    upload_id=None,
                    source_uri="https://example.test/source.txt",
                    source_type="research_paper",
                    weight=1.0,
                    metadata={},
                ),
            )
    return source.id, changes == [True]


def _make_series_profile() -> SeriesProfile:
    """Return one series-profile fixture for source-intake storage tests."""
    now = dt.datetime.now(dt.UTC)
    profile_id = uuid.uuid4()
    return SeriesProfile(
        id=profile_id,
        slug=f"transition-{profile_id}",
        title="Transition Property",
        description="Profile for transition property tests.",
        configuration={"tone": "clear"},
        guardrails={},
        created_at=now,
        updated_at=now,
    )


def _make_ingestion_job(series_profile_id: uuid.UUID) -> IngestionJob:
    """Return one awaiting-sources ingestion job fixture."""
    now = dt.datetime.now(dt.UTC)
    return IngestionJob(
        id=uuid.uuid4(),
        series_profile_id=series_profile_id,
        target_episode_id=None,
        status=IngestionStatus.PENDING,
        requested_at=now,
        started_at=None,
        completed_at=None,
        error_message=None,
        created_at=now,
        updated_at=now,
        intake_state=IntakeState.AWAITING_SOURCES,
    )

"""Storage tests for the generation-run liveness observation reader."""

import datetime as dt
import typing as typ
import uuid

import pytest

from episodic.canonical.domain import CheckpointStatus, GenerationRunStatus
from episodic.canonical.storage.generation_run_liveness import (
    SqlAlchemyGenerationRunLivenessReader,
)
from tests.canonical_storage._generation_run_liveness_support import (
    checkpoint_record,
    seed_run,
    table_rows,
)
from tests.canonical_storage._generation_run_support import NOW

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.generation_run_liveness_ports import RunObservationPage


async def _seed_ordered_runs(
    session_factory: async_sessionmaker[AsyncSession],
    run_ids: list[uuid.UUID],
) -> None:
    """Seed one terminal run and ordered non-terminal runs for paging."""
    await seed_run(
        session_factory,
        run_id=uuid.UUID(int=0),
        status=GenerationRunStatus.SUCCEEDED,
        created_at=NOW,
    )
    statuses = (
        GenerationRunStatus.PENDING,
        GenerationRunStatus.RUNNING,
        GenerationRunStatus.PAUSED,
    )
    for index, run_id in enumerate(run_ids):
        await seed_run(
            session_factory,
            run_id=run_id,
            status=statuses[index % len(statuses)],
            created_at=NOW + dt.timedelta(seconds=index),
            lease_expires_at=NOW + dt.timedelta(minutes=5),
        )


def _page_sizes(pages: list[RunObservationPage]) -> list[int]:
    """Return the observation count of each page."""
    return [len(page.observations) for page in pages]


def _observed_ids(pages: list[RunObservationPage]) -> list[uuid.UUID]:
    """Return observed run identifiers across pages in order."""
    return [observation.run_id for page in pages for observation in page.observations]


@pytest.mark.asyncio
async def test_empty_database_yields_one_empty_page(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An empty snapshot still supplies the database instant."""
    reader = SqlAlchemyGenerationRunLivenessReader(session_factory)
    pages = [page async for page in reader.observe_non_terminal_runs(page_size=2)]
    assert len(pages) == 1, len(pages)
    assert pages[0].observations == (), pages[0].observations
    assert pages[0].database_now.tzinfo is not None, pages[0].database_now.tzinfo


@pytest.mark.asyncio
async def test_pages_are_ordered_complete_and_share_one_snapshot(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Non-terminal runs arrive in id order, one page at a time."""
    run_ids = [uuid.UUID(int=index) for index in range(1, 6)]
    await _seed_ordered_runs(session_factory, run_ids)
    reader = SqlAlchemyGenerationRunLivenessReader(session_factory)
    pages = [page async for page in reader.observe_non_terminal_runs(page_size=2)]
    assert _page_sizes(pages) == [2, 2, 1], _page_sizes(pages)
    assert all(page.database_now == pages[0].database_now for page in pages), (
        "expected all((page.database_now == pages[0].database_now for page in pages))"
    )
    assert _observed_ids(pages) == run_ids, _observed_ids(pages)


@pytest.mark.asyncio
async def test_exact_page_multiple_ends_with_empty_page(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A full last page is followed by an empty page proving completion."""
    for index in range(1, 5):
        await seed_run(
            session_factory,
            run_id=uuid.UUID(int=index),
            created_at=NOW,
        )
    reader = SqlAlchemyGenerationRunLivenessReader(session_factory)
    pages = [page async for page in reader.observe_non_terminal_runs(page_size=2)]
    assert [len(page.observations) for page in pages] == [2, 2, 0], [
        len(page.observations) for page in pages
    ]
    assert pages[-1].database_now == pages[0].database_now, pages[-1].database_now


@pytest.mark.asyncio
async def test_oldest_open_checkpoint_ignores_closed_statuses(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Only checkpoints in ``created`` contribute to the oldest open instant."""
    run_id = uuid.UUID(int=10)
    await seed_run(session_factory, run_id=run_id)
    records = (
        checkpoint_record(
            run_id,
            status=CheckpointStatus.RESPONDED,
            created_at=NOW - dt.timedelta(days=2),
        ),
        checkpoint_record(
            run_id,
            status=CheckpointStatus.CREATED,
            created_at=NOW - dt.timedelta(hours=5),
        ),
        checkpoint_record(
            run_id,
            status=CheckpointStatus.TIMED_OUT,
            created_at=NOW - dt.timedelta(days=1),
        ),
        checkpoint_record(
            run_id,
            status=CheckpointStatus.CANCELLED,
            created_at=NOW - dt.timedelta(days=1),
        ),
        checkpoint_record(
            run_id,
            status=CheckpointStatus.CREATED,
            created_at=NOW - dt.timedelta(hours=1),
        ),
    )
    async with session_factory() as session:
        session.add_all(records)
        await session.commit()
    reader = SqlAlchemyGenerationRunLivenessReader(session_factory)
    pages = [page async for page in reader.observe_non_terminal_runs(page_size=5)]
    observations = [observation for page in pages for observation in page.observations]
    assert len(observations) == 1, len(observations)
    assert observations[0].oldest_open_checkpoint_at == NOW - dt.timedelta(hours=5), (
        observations[0].oldest_open_checkpoint_at
    )


@pytest.mark.asyncio
async def test_stuck_run_last_in_key_order_is_observed_across_pages(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A page boundary cannot hide a newer stuck run (INV-COMPLETE)."""
    for index in range(1, 6):
        await seed_run(
            session_factory,
            run_id=uuid.UUID(int=index),
            status=GenerationRunStatus.RUNNING,
            created_at=NOW,
            started_at=NOW,
            lease_expires_at=NOW + dt.timedelta(hours=1),
        )
    stuck_id = uuid.UUID(int=6)
    await seed_run(
        session_factory,
        run_id=stuck_id,
        status=GenerationRunStatus.PENDING,
        created_at=NOW - dt.timedelta(hours=5),
    )
    reader = SqlAlchemyGenerationRunLivenessReader(session_factory)
    pages = [page async for page in reader.observe_non_terminal_runs(page_size=2)]
    observed_ids = {
        observation.run_id for page in pages for observation in page.observations
    }
    assert stuck_id in observed_ids, observed_ids
    assert len(observed_ids) == 6, len(observed_ids)


@pytest.mark.asyncio
async def test_observation_is_read_only(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Observing writes no row to either table (INV-READONLY)."""
    await seed_run(
        session_factory,
        run_id=uuid.UUID(int=1),
        status=GenerationRunStatus.RUNNING,
        lease_expires_at=NOW - dt.timedelta(minutes=20),
    )
    before = await table_rows(session_factory)
    reader = SqlAlchemyGenerationRunLivenessReader(session_factory)
    _ = [page async for page in reader.observe_non_terminal_runs(page_size=5)]
    after = await table_rows(session_factory)
    assert after == before, after


@pytest.mark.asyncio
async def test_non_positive_page_size_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The reader rejects a non-positive page size before querying."""
    reader = SqlAlchemyGenerationRunLivenessReader(session_factory)
    with pytest.raises(ValueError, match="page_size"):
        _ = [page async for page in reader.observe_non_terminal_runs(page_size=0)]

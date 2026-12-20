"""Shared storage helpers for generation-run liveness and recovery tests."""

import datetime as dt  # ruff: ignore[typing-only-standard-library-import] - default argument is evaluated at import time.
import typing as typ
import uuid

import sqlalchemy as sa

from episodic.canonical.domain import (
    CheckpointAction,
    CheckpointStatus,
    GenerationRunStatus,
)
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.generation_run_models import GenerationRunRecord
from episodic.canonical.storage.review_checkpoint_models import ReviewCheckpointRecord
from tests.canonical_storage._generation_run_support import (
    NOW,
    GenerationRunFixture,
    make_generation_run,
    persist_generation_run_prerequisites,
)

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


# pylint: disable-next=too-many-arguments  # Explicit fixture fields.
async def seed_run(  # ruff: ignore[too-many-arguments] - explicit fixture fields.
    session_factory: async_sessionmaker[AsyncSession],
    *,
    run_id: uuid.UUID,
    status: GenerationRunStatus = GenerationRunStatus.PENDING,
    created_at: dt.datetime = NOW,
    updated_at: dt.datetime | None = None,
    started_at: dt.datetime | None = None,
    lease_expires_at: dt.datetime | None = None,
) -> None:
    """Persist a run with explicit storage-only lifecycle fields."""
    run = make_generation_run(
        GenerationRunFixture(run_id=run_id, created_at=created_at)
    )
    await persist_generation_run_prerequisites(session_factory, run)
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.generation_runs.create_run(run)
        await uow.commit()
    async with session_factory() as session:
        await session.execute(
            sa
            .update(GenerationRunRecord)
            .where(GenerationRunRecord.id == run_id)
            .values(
                status=status,
                created_at=created_at,
                updated_at=created_at if updated_at is None else updated_at,
                started_at=started_at,
                lease_expires_at=lease_expires_at,
            )
        )
        await session.commit()


def checkpoint_record(
    run_id: uuid.UUID,
    *,
    status: CheckpointStatus,
    created_at: dt.datetime,
    checkpoint_id: uuid.UUID | None = None,
) -> ReviewCheckpointRecord:
    """Build one checkpoint row with a valid status-shaped response."""
    responded = status is CheckpointStatus.RESPONDED
    return ReviewCheckpointRecord(
        id=checkpoint_id or uuid.uuid7(),
        generation_run_id=run_id,
        node="review",
        prompt="Approve the draft?",
        options=["approve", "request_changes"],
        status=status,
        response_action=CheckpointAction.APPROVE if responded else None,
        response_payload={},
        resolved_at=created_at if responded else None,
        responded_by="reviewer@example.test" if responded else None,
        created_at=created_at,
        updated_at=created_at,
    )


async def table_rows(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[list[sa.Row[typ.Any]], list[sa.Row[typ.Any]]]:
    """Return complete generation-run and checkpoint rows for digest checks."""
    async with session_factory() as session:
        runs = list(
            (
                await session.execute(
                    sa.select(GenerationRunRecord.__table__).order_by(
                        GenerationRunRecord.__table__.c.id
                    )
                )
            ).all()
        )
        checkpoints = list(
            (
                await session.execute(
                    sa.select(ReviewCheckpointRecord.__table__).order_by(
                        ReviewCheckpointRecord.__table__.c.id
                    )
                )
            ).all()
        )
    return runs, checkpoints

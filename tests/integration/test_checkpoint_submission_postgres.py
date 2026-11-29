r"""Focused real-PostgreSQL evidence for checkpoint submission.

Py-PGlite serves one backend and blocks a second session, so it cannot show
row-lock contention or concurrent-writer ordering. These tests run only when
``EPISODIC_TEST_POSTGRES_DSN`` names a dedicated disposable database: the
fixture resets that database's ``public`` schema and applies Alembic head.
Never point it at an application database.

Run with::

    EPISODIC_TEST_POSTGRES_DSN=postgresql+psycopg://... \\
        uv run pytest -m slow tests/integration/test_checkpoint_submission_postgres.py
"""

import asyncio
import datetime as dt
import os
import typing as typ

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.domain_enums import CheckpointAction
from episodic.canonical.generation_run_errors import (
    CheckpointAlreadyTerminal,
    RunAlreadyTerminal,
)
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.alembic_helpers import apply_migrations
from episodic.canonical.storage.generation_run_models import GenerationRunRecord
from episodic.generation.checkpoint_submission import (
    CheckpointResolvedError,
    CheckpointSubmission,
    CheckpointSubmissionResult,
    CheckpointSubmissionService,
)
from tests.canonical_storage._generation_run_support import (
    commit_run_and_checkpoint,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

DSN_ENV = "EPISODIC_TEST_POSTGRES_DSN"
NOW = dt.datetime(2026, 8, 6, 11, 0, tzinfo=dt.UTC)
_ACTOR = "editor@example.com"


def _async_dsn(raw: str) -> str:
    """Return a psycopg async SQLAlchemy URL for the supplied database."""
    if raw.startswith("postgresql+psycopg://"):
        return raw
    if raw.startswith("postgresql+asyncpg://"):
        return raw.replace("postgresql+asyncpg://", "postgresql+psycopg://", 1)
    if raw.startswith("postgresql://"):
        return raw.replace("postgresql://", "postgresql+psycopg://", 1)
    msg = f"{DSN_ENV} must be a postgresql:// URL"
    raise ValueError(msg)


@pytest.fixture(scope="session")
def postgres_dsn() -> str:
    """Return the disposable database URL or skip the opt-in tier."""
    raw = os.environ.get(DSN_ENV)
    if not raw:
        pytest.skip(f"{DSN_ENV} is not set; real-PostgreSQL evidence is opt-in")
    return _async_dsn(raw)


@pytest_asyncio.fixture
async def session_factory(
    postgres_dsn: str,
) -> cabc.AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Reset and migrate the disposable database, then yield its sessions."""
    engine = create_async_engine(postgres_dsn, poolclass=NullPool)
    async with engine.begin() as connection:
        await connection.execute(sa.text("DROP SCHEMA IF EXISTS public CASCADE"))
        await connection.execute(sa.text("CREATE SCHEMA public"))
    await apply_migrations(engine)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


def _submission(run_id: uuid.UUID, checkpoint_id: uuid.UUID) -> CheckpointSubmission:
    """Return one approve command for the seeded checkpoint."""
    return CheckpointSubmission(
        run_id=run_id,
        checkpoint_id=checkpoint_id,
        action=CheckpointAction.APPROVE,
        payload={"notes": "Concurrency evidence."},
        responder=_ACTOR,
    )


def _service(
    session_factory: async_sessionmaker[AsyncSession],
) -> CheckpointSubmissionService:
    """Build a submission service over independent sessions."""
    return CheckpointSubmissionService(
        lambda: SqlAlchemyUnitOfWork(session_factory),
        clock=lambda: NOW,
    )


async def _state(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    checkpoint_id: uuid.UUID,
) -> tuple[str, tuple[int, ...]]:
    """Return the checkpoint status and committed event sequences."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        checkpoint = await uow.generation_runs.get_checkpoint(checkpoint_id)
        events = await uow.generation_runs.list_events(run_id)
    assert checkpoint is not None, "the seeded checkpoint must exist"
    return checkpoint.status.value, tuple(int(event.seq) for event in events)


@pytest.mark.slow
@pytest.mark.asyncio
async def test_waiting_submission_reloads_a_committed_terminal_status(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A submission blocked on the run lock must observe a terminal commit."""
    seeded = await commit_run_and_checkpoint(session_factory)
    locked = asyncio.Event()
    release = asyncio.Event()

    async def hold_run_lock() -> None:
        """Hold the run row, then commit a terminal status before releasing."""
        async with session_factory() as session, session.begin():
            await session.execute(
                sa
                .select(GenerationRunRecord.id)
                .where(GenerationRunRecord.id == seeded.run_id)
                .with_for_update()
            )
            locked.set()
            await release.wait()
            await session.execute(
                sa
                .update(GenerationRunRecord)
                .where(GenerationRunRecord.id == seeded.run_id)
                .values(
                    status=GenerationRunStatus.FAILED,
                    ended_at=NOW,
                    updated_at=NOW,
                )
            )

    lock_holder = asyncio.create_task(hold_run_lock())
    await locked.wait()
    submitter = asyncio.create_task(
        _service(session_factory).submit(
            _submission(seeded.run_id, seeded.checkpoint_id)
        )
    )
    done, _ = await asyncio.wait({submitter}, timeout=0.5)
    assert not done, "the submission must block behind the run row lock"
    release.set()
    await lock_holder

    with pytest.raises(RunAlreadyTerminal):
        await submitter
    status, sequences = await _state(
        session_factory, seeded.run_id, seeded.checkpoint_id
    )
    assert status == "created", status
    assert sequences == (), sequences


@pytest.mark.slow
@pytest.mark.asyncio
async def test_racing_responses_commit_exactly_one_response_event(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Two concurrent submissions produce one winner and one conflict."""
    seeded = await commit_run_and_checkpoint(session_factory)
    results = await asyncio.gather(
        _service(session_factory).submit(
            _submission(seeded.run_id, seeded.checkpoint_id)
        ),
        _service(session_factory).submit(
            _submission(seeded.run_id, seeded.checkpoint_id)
        ),
        return_exceptions=True,
    )

    winners = [
        result for result in results if isinstance(result, CheckpointSubmissionResult)
    ]
    conflicts = [
        result
        for result in results
        if isinstance(result, CheckpointResolvedError | CheckpointAlreadyTerminal)
    ]
    assert len(winners) == 1, results
    assert len(conflicts) == 1, results
    status, sequences = await _state(
        session_factory, seeded.run_id, seeded.checkpoint_id
    )
    assert status == "responded", status
    assert sequences == (1,), sequences

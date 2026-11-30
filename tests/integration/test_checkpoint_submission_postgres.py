r"""Focused real-PostgreSQL evidence for checkpoint submission.

Py-PGlite cannot show row-lock contention. These tests are opt-in, isolate
themselves in a unique schema, and never drop or migrate ``public``.

Run with ``EPISODIC_TEST_POSTGRES_DSN=postgresql+psycopg://...`` and
``uv run pytest -m slow tests/integration/test_checkpoint_submission_postgres.py``.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import os
import typing as typ
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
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
from tests.integration._checkpoint_lock_probe import (
    CONNECT_TIMEOUT,
    TEST_TIMEOUT,
    _drop_schema_if_idle,
    _settle_tasks,
    _wait_for_settlement,
    _wait_for_waiting_locks,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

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


@dc.dataclass(frozen=True, slots=True)
class PostgresHarness:
    """The isolated schema's engines, each with a per-test application name."""

    engine: AsyncEngine
    holder_engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    holder_session_factory: async_sessionmaker[AsyncSession]
    dsn: str
    schema: str
    submitter_app: str
    holder_app: str
    pending_tasks: list[asyncio.Task[object]]


@pytest.fixture(scope="session")
def postgres_dsn() -> str:
    """Return the database URL or skip the opt-in tier."""
    raw = os.environ.get(DSN_ENV)
    if not raw:
        pytest.skip(f"{DSN_ENV} is not set; real-PostgreSQL evidence is opt-in")
    return _async_dsn(raw)


@pytest_asyncio.fixture
async def postgres(
    postgres_dsn: str,
) -> cabc.AsyncIterator[PostgresHarness]:
    """Create a unique schema, migrate it, and drop only that schema."""
    suffix = uuid.uuid4().hex[:8]
    schema = f"episodic_ckpt_{suffix}"
    submitter_app = f"episodic-ckpt-submit-{suffix}"
    holder_app = f"episodic-ckpt-holder-{suffix}"
    admin = create_async_engine(
        postgres_dsn,
        poolclass=NullPool,
        connect_args={"connect_timeout": CONNECT_TIMEOUT},
    )
    async with admin.begin() as connection:
        await connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
    await admin.dispose()

    options = f"-csearch_path={schema} -capplication_name={submitter_app}"
    engine = create_async_engine(
        postgres_dsn,
        poolclass=NullPool,
        connect_args={"options": options, "connect_timeout": CONNECT_TIMEOUT},
    )
    holder_engine = create_async_engine(
        postgres_dsn,
        poolclass=NullPool,
        connect_args={
            "options": f"-csearch_path={schema} -capplication_name={holder_app}",
            "connect_timeout": CONNECT_TIMEOUT,
        },
    )
    pending_tasks: list[asyncio.Task[object]] = []
    try:
        await apply_migrations(engine)
        yield PostgresHarness(
            engine=engine,
            holder_engine=holder_engine,
            session_factory=async_sessionmaker(
                engine,
                class_=AsyncSession,
                expire_on_commit=False,
            ),
            holder_session_factory=async_sessionmaker(
                holder_engine,
                class_=AsyncSession,
                expire_on_commit=False,
            ),
            dsn=postgres_dsn,
            schema=schema,
            submitter_app=submitter_app,
            holder_app=holder_app,
            pending_tasks=pending_tasks,
        )
    finally:
        await holder_engine.dispose()
        await engine.dispose()
        await _drop_schema_if_idle(
            postgres_dsn,
            schema,
            (submitter_app, holder_app),
            pending_workers=len(pending_tasks),
        )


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


@dc.dataclass(slots=True)
class _LockSignals:
    """Signals that the run row is held and may now be released."""

    locked: asyncio.Event
    release: asyncio.Event


async def _hold_run_lock(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    signals: _LockSignals,
    *,
    terminal: bool,
) -> None:
    """Hold the run row until released, optionally committing a terminal status."""
    locked = signals.locked
    release = signals.release
    async with session_factory() as session, session.begin():
        await session.execute(
            sa
            .select(GenerationRunRecord.id)
            .where(GenerationRunRecord.id == run_id)
            .with_for_update()
        )
        locked.set()
        try:
            await asyncio.wait_for(release.wait(), TEST_TIMEOUT)
        except TimeoutError:
            return
        if not terminal:
            return
        await session.execute(
            sa
            .update(GenerationRunRecord)
            .where(GenerationRunRecord.id == run_id)
            .values(
                status=GenerationRunStatus.FAILED,
                ended_at=NOW,
                updated_at=NOW,
            )
        )


@pytest.mark.slow
@pytest.mark.asyncio
async def test_waiting_submission_reloads_a_committed_terminal_status(
    postgres: PostgresHarness,
) -> None:
    """A submission blocked on the run lock observes a terminal commit."""
    seeded = await commit_run_and_checkpoint(postgres.session_factory)
    signals = _LockSignals(locked=asyncio.Event(), release=asyncio.Event())
    lock_holder = asyncio.create_task(
        _hold_run_lock(
            postgres.holder_session_factory,
            seeded.run_id,
            signals,
            terminal=True,
        )
    )
    tasks: list[asyncio.Task[object]] = [lock_holder]
    try:
        await asyncio.wait_for(signals.locked.wait(), TEST_TIMEOUT)
        submitter = asyncio.create_task(
            _service(postgres.session_factory).submit(
                _submission(seeded.run_id, seeded.checkpoint_id)
            )
        )
        tasks.append(submitter)
        await _wait_for_waiting_locks(postgres.engine, 1, postgres.submitter_app)
        signals.release.set()
        await _wait_for_settlement(lock_holder)
        await _wait_for_settlement(submitter)
        with pytest.raises(RunAlreadyTerminal):
            await submitter
    finally:
        signals.release.set()
        await _settle_tasks(*tasks, pending_sink=postgres.pending_tasks)
    status, sequences = await _state(
        postgres.session_factory, seeded.run_id, seeded.checkpoint_id
    )
    assert status == "created", status
    assert sequences == (), sequences


async def _race_submissions(
    postgres: PostgresHarness,
    run_id: uuid.UUID,
    checkpoint_id: uuid.UUID,
) -> list[object]:
    """Hold the run lock, release two barrier-synchronised submissions, collect both."""
    signals = _LockSignals(locked=asyncio.Event(), release=asyncio.Event())
    lock_holder = asyncio.create_task(
        _hold_run_lock(
            postgres.holder_session_factory,
            run_id,
            signals,
            terminal=False,
        )
    )
    tasks: list[asyncio.Task[object]] = [lock_holder]
    try:
        await asyncio.wait_for(signals.locked.wait(), TEST_TIMEOUT)
        barrier = asyncio.Barrier(2)

        async def submit() -> CheckpointSubmissionResult:
            """Start both submissions together after the barrier opens."""
            await barrier.wait()
            return await _service(postgres.session_factory).submit(
                _submission(run_id, checkpoint_id)
            )

        first = asyncio.create_task(submit())
        tasks.append(first)
        second = asyncio.create_task(submit())
        tasks.append(second)
        await _wait_for_waiting_locks(postgres.engine, 2, postgres.submitter_app)
        signals.release.set()
        await _wait_for_settlement(lock_holder)
        await _wait_for_settlement(first, second)
        collected = await asyncio.gather(first, second, return_exceptions=True)
    finally:
        signals.release.set()
        await _settle_tasks(*tasks, pending_sink=postgres.pending_tasks)
    return list(collected)


@pytest.mark.slow
@pytest.mark.asyncio
async def test_racing_responses_commit_exactly_one_response_event(
    postgres: PostgresHarness,
) -> None:
    """Two submissions blocked together produce one winner and one conflict."""
    seeded = await commit_run_and_checkpoint(postgres.session_factory)
    results = await _race_submissions(postgres, seeded.run_id, seeded.checkpoint_id)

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
        postgres.session_factory, seeded.run_id, seeded.checkpoint_id
    )
    assert status == "responded", status
    assert sequences == (1,), sequences


async def _schema_exists(dsn: str, schema: str) -> bool:
    """Return whether the named schema is still present."""
    engine = create_async_engine(
        dsn,
        poolclass=NullPool,
        connect_args={"connect_timeout": CONNECT_TIMEOUT},
    )
    try:
        async with engine.connect() as connection:
            found = await connection.scalar(
                sa.text(
                    "SELECT count(*) FROM information_schema.schemata "
                    "WHERE schema_name = :schema"
                ),
                {"schema": schema},
            )
        return bool(found)
    finally:
        await engine.dispose()


@pytest.mark.slow
@pytest.mark.asyncio
async def test_schema_drop_defers_to_a_connected_test_session(
    postgres: PostgresHarness,
) -> None:
    """A live test session keeps its schema until the session disconnects."""
    async with postgres.holder_engine.connect():
        with pytest.warns(UserWarning, match="still connected"):
            await _drop_schema_if_idle(
                postgres.dsn, postgres.schema, (postgres.holder_app,)
            )
        assert await _schema_exists(postgres.dsn, postgres.schema), (
            "the schema must survive while its session is connected"
        )
    with pytest.warns(UserWarning, match="still pending"):
        await _drop_schema_if_idle(
            postgres.dsn,
            postgres.schema,
            (postgres.holder_app,),
            pending_workers=1,
        )
    assert await _schema_exists(postgres.dsn, postgres.schema), (
        "a pending worker must defer the drop without a visible session"
    )
    await _drop_schema_if_idle(postgres.dsn, postgres.schema, (postgres.holder_app,))
    assert not await _schema_exists(postgres.dsn, postgres.schema), (
        "the schema must be dropped after its session disconnects"
    )

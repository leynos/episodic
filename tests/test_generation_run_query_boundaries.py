"""Read-only boundary tests for generation-run GET paths.

The first group serves a GET through the real app with a unit of work that
exposes only the read methods those paths need; any write or unknown repository
call raises. The second group uses the real SQL adapters with a ``before_flush``
listener, so an insert, update, or flush during a GET fails at the session
seam even when the fake store cannot see it.
"""

import dataclasses as dc
import typing as typ

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy import event, orm

from episodic.api import create_app
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.generation_run_models import GenerationRunRecord
from tests.canonical_storage._generation_run_support import make_checkpoint
from tests.fixtures.api import build_api_dependencies
from tests.fixtures.episode_regeneration import seed_regenerable_episode
from tests.fixtures.generation_run_api import HeaderPrincipalAuthorization

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import contextlib
    import uuid
    from types import TracebackType

    from httpx._transports.asgi import _ASGIApp
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.domain import GenerationRun

PRINCIPAL = "principal-a"


class _ReadOnlyRuns:
    """Store double exposing only the collection and event reads."""

    def __init__(self, run: GenerationRun) -> None:
        """Bind the single run every read returns."""
        self._run = run

    async def get_run(self, run_id: uuid.UUID) -> GenerationRun | None:
        """Return the bound run for its own identifier."""
        return self._run if run_id == self._run.id else None

    async def list_runs(
        self,
        episode_id: uuid.UUID,
        **kwargs: object,
    ) -> tuple[GenerationRun, ...]:
        """Return the bound run for its episode."""
        del kwargs
        return (self._run,) if episode_id == self._run.episode_id else ()

    async def count_runs(self, episode_id: uuid.UUID, **kwargs: object) -> int:
        """Count the bound run for its episode."""
        del kwargs
        return int(episode_id == self._run.episode_id)

    async def list_events(
        self,
        run_id: uuid.UUID,
        **kwargs: object,
    ) -> tuple[object, ...]:
        """Return no events for any run."""
        del run_id, kwargs
        return ()

    async def count_events(self, run_id: uuid.UUID, **kwargs: object) -> int:
        """Count no events for any run."""
        del run_id, kwargs
        return 0

    def __getattr__(self, name: str) -> typ.NoReturn:
        """Fail loudly if a GET path reaches a write or unknown operation."""
        msg = f"GET path attempted a write or unknown store operation: {name}"
        raise AssertionError(msg)


class _ReadOnlyEpisodes:
    """Episode store double that only answers the existence read."""

    async def get(self, episode_id: uuid.UUID) -> object:
        """Return a placeholder episode for any identifier."""
        del episode_id
        return object()

    def __getattr__(self, name: str) -> typ.NoReturn:
        """Fail loudly if a GET path reaches an unknown episode operation."""
        msg = f"GET path attempted an unknown episode operation: {name}"
        raise AssertionError(msg)


class _ReadOnlyUnitOfWork:
    """Unit of work exposing only the read-only stores."""

    def __init__(self, run: GenerationRun) -> None:
        """Bind the read-only run and episode stores."""
        self.generation_runs = _ReadOnlyRuns(run)
        self.episodes = _ReadOnlyEpisodes()

    async def __aenter__(self) -> typ.Self:
        """Enter the read-only transaction scope."""
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Leave the scope without suppressing exceptions."""
        del exc_info


def _client(
    session_factory: async_sessionmaker[AsyncSession],
    uow_factory: cabc.Callable[[], contextlib.AbstractAsyncContextManager[object]],
    *,
    headers: dict[str, str] | None = None,
) -> httpx.AsyncClient:
    """Build an ASGI client over the supplied unit-of-work factory."""
    dependencies = dc.replace(
        build_api_dependencies(session_factory),
        authorization=HeaderPrincipalAuthorization(),
        uow_factory=uow_factory,
    )
    transport = httpx.ASGITransport(app=typ.cast("_ASGIApp", create_app(dependencies)))
    return httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers=dict(
            {"Authorization": f"Bearer {PRINCIPAL}"} if headers is None else headers
        ),
    )


@pytest.mark.asyncio
async def test_episode_collection_reads_without_writes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The episode collection GET uses only ownership, list, and count reads."""
    run = dc.replace(_run(), actor=PRINCIPAL)
    async with _client(session_factory, lambda: _ReadOnlyUnitOfWork(run)) as client:
        response = await client.get(f"/v1/episodes/{run.episode_id}/generation-runs")

    assert response.status_code == 200, response.text
    assert response.json()["total"] == 1, response.text


@pytest.mark.asyncio
async def test_run_status_reads_without_writes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The run-status GET uses only the run lookup."""
    run = dc.replace(_run(), actor=PRINCIPAL)
    async with _client(session_factory, lambda: _ReadOnlyUnitOfWork(run)) as client:
        response = await client.get(f"/v1/generation-runs/{run.id}")

    assert response.status_code == 200, response.text
    assert response.json()["id"] == str(run.id), response.text


@pytest.mark.asyncio
async def test_run_events_read_without_writes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The events GET uses only the run lookup and event reads."""
    run = dc.replace(_run(), actor=PRINCIPAL)
    async with _client(session_factory, lambda: _ReadOnlyUnitOfWork(run)) as client:
        response = await client.get(f"/v1/generation-runs/{run.id}/events")

    assert response.status_code == 200, response.text
    assert response.json()["items"] == [], response.text


def _run() -> GenerationRun:
    """Build one deterministic pending run."""
    from tests.test_generation_run_port_contract import make_generation_run

    return make_generation_run()


class _WriteSpy:
    """Record flush counts and the objects present at each flush."""

    def __init__(self) -> None:
        """Initialize empty flush, statement, and object lists."""
        self.flushes = 0
        self.statements: list[str] = []
        self.new: list[object] = []
        self.dirty: list[object] = []
        self.deleted: list[object] = []


class _SpyUnitOfWork(SqlAlchemyUnitOfWork):
    """SQL unit of work that records any flush during the request."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        spy: _WriteSpy,
    ) -> None:
        """Bind the real session factory and the recording spy."""
        super().__init__(session_factory)
        self._spy = spy

    async def __aenter__(self) -> typ.Self:
        """Enter the real unit of work and attach the write listeners."""
        await super().__aenter__()
        session = typ.cast("AsyncSession", self._session)
        event.listen(session.sync_session, "before_flush", self._record_flush)
        event.listen(
            session.sync_session,
            "do_orm_execute",
            self._record_statement,
        )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Record any unflushed objects before the session tears down."""
        session = typ.cast("AsyncSession", self._session)
        self._spy.new.extend(session.new)
        self._spy.dirty.extend(session.dirty)
        self._spy.deleted.extend(session.deleted)
        await super().__aexit__(exc_type, exc, traceback)

    def _record_statement(self, state: orm.ORMExecuteState) -> None:
        """Record direct INSERT, UPDATE, or DELETE statements."""
        statement = str(state.statement).lstrip().upper()
        for verb in ("INSERT", "UPDATE", "DELETE"):
            if statement.startswith(verb):
                self._spy.statements.append(verb)
                return

    def _record_flush(
        self,
        session: orm.Session,
        flush_context: object,
        instances: object,
    ) -> None:
        """Record the flush and every pending object."""
        del flush_context, instances
        self._spy.flushes += 1
        self._spy.new.extend(session.new)
        self._spy.dirty.extend(session.dirty)
        self._spy.deleted.extend(session.deleted)


def _assert_no_writes(spy: _WriteSpy) -> None:
    """Assert the request performed no flush or pending write."""
    assert spy.flushes == 0, spy.flushes
    assert spy.statements == [], spy.statements
    assert spy.new == [], spy.new
    assert spy.dirty == [], spy.dirty
    assert spy.deleted == [], spy.deleted


@dc.dataclass(frozen=True, slots=True)
class _SqlReadCase:
    """One real-SQL GET path and its address template."""

    path_template: str


_SQL_READ_CASES = (
    pytest.param(
        _SqlReadCase("/v1/episodes/{episode_id}/generation-runs"),
        id="collection",
    ),
    pytest.param(
        _SqlReadCase("/v1/generation-runs/{run_id}"),
        id="run-status",
    ),
    pytest.param(
        _SqlReadCase("/v1/generation-runs/{run_id}/events"),
        id="events",
    ),
)


@pytest.mark.parametrize("case", _SQL_READ_CASES)
@pytest.mark.asyncio
async def test_sql_get_paths_perform_no_writes(
    session_factory: async_sessionmaker[AsyncSession],
    case: _SqlReadCase,
) -> None:
    """Each real-SQL GET path never flushes or stages a write."""
    seeded = await seed_regenerable_episode(session_factory)
    path = case.path_template.format(
        episode_id=seeded.episode_id,
        run_id=seeded.predecessor_run_id,
    )
    spy = _WriteSpy()
    async with _client(
        session_factory,
        lambda: _SpyUnitOfWork(session_factory, spy),
    ) as client:
        response = await client.get(path)

    assert response.status_code == 200, response.text
    _assert_no_writes(spy)


@pytest.mark.asyncio
async def test_write_spy_records_a_real_flush(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A deliberate write proves the flush listener is active."""
    seeded = await seed_regenerable_episode(session_factory)
    spy = _WriteSpy()
    async with _SpyUnitOfWork(session_factory, spy) as uow:
        await uow.generation_runs.create_checkpoint(
            make_checkpoint(seeded.predecessor_run_id)
        )
        await uow.commit()

    assert spy.flushes >= 1, spy.flushes
    assert spy.new, spy.new


@pytest.mark.asyncio
async def test_write_spy_records_a_direct_sql_write(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A raw UPDATE is detected even though no ORM flush occurs."""
    seeded = await seed_regenerable_episode(session_factory)
    spy = _WriteSpy()
    async with _SpyUnitOfWork(session_factory, spy) as uow:
        session = typ.cast("AsyncSession", uow._session)
        await session.execute(
            sa.text(
                "UPDATE generation_runs SET updated_at = updated_at WHERE id = :id"
            ),
            {"id": seeded.predecessor_run_id},
        )

    assert spy.flushes == 0, spy.flushes
    assert spy.statements == ["UPDATE"], spy.statements


@pytest.mark.asyncio
async def test_write_spy_records_unflushed_objects(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An object added without a flush is still reported."""
    spy = _WriteSpy()
    async with _SpyUnitOfWork(session_factory, spy) as uow:
        session = typ.cast("AsyncSession", uow._session)
        session.add(GenerationRunRecord())

    assert spy.flushes == 0, spy.flushes
    assert spy.new, spy.new

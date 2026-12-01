"""Read-only boundary tests for generation-run GET paths.

Each test serves a GET through the real app with a unit of work that exposes
only the read methods those paths need. Any write or unknown repository call
raises, so a future change that mutates during a query fails the test at the
storage seam.
"""

import dataclasses as dc
import typing as typ

import httpx
import pytest

from episodic.api import create_app
from tests.fixtures.api import build_api_dependencies
from tests.fixtures.generation_run_api import HeaderPrincipalAuthorization

if typ.TYPE_CHECKING:
    import uuid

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
    run: GenerationRun,
) -> httpx.AsyncClient:
    """Build an ASGI client whose unit of work refuses every write."""
    dependencies = dc.replace(
        build_api_dependencies(session_factory),
        authorization=HeaderPrincipalAuthorization(),
        uow_factory=lambda: _ReadOnlyUnitOfWork(run),
    )
    transport = httpx.ASGITransport(app=typ.cast("_ASGIApp", create_app(dependencies)))
    return httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"Authorization": f"Bearer {PRINCIPAL}"},
    )


@pytest.mark.asyncio
async def test_episode_collection_reads_without_writes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The episode collection GET uses only ownership, list, and count reads."""
    run = dc.replace(_run(), actor=PRINCIPAL)
    async with _client(session_factory, run) as client:
        response = await client.get(f"/v1/episodes/{run.episode_id}/generation-runs")

    assert response.status_code == 200, response.text
    assert response.json()["total"] == 1, response.text


@pytest.mark.asyncio
async def test_run_status_reads_without_writes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The run-status GET uses only the run lookup."""
    run = dc.replace(_run(), actor=PRINCIPAL)
    async with _client(session_factory, run) as client:
        response = await client.get(f"/v1/generation-runs/{run.id}")

    assert response.status_code == 200, response.text
    assert response.json()["id"] == str(run.id), response.text


@pytest.mark.asyncio
async def test_run_events_read_without_writes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The events GET uses only the run lookup and event reads."""
    run = dc.replace(_run(), actor=PRINCIPAL)
    async with _client(session_factory, run) as client:
        response = await client.get(f"/v1/generation-runs/{run.id}/events")

    assert response.status_code == 200, response.text
    assert response.json()["items"] == [], response.text


def _run() -> GenerationRun:
    """Build one deterministic pending run."""
    from tests.test_generation_run_port_contract import make_generation_run

    return make_generation_run()

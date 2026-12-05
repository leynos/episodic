"""Integration tests for the episode generation-run collection endpoint.

Coverage includes ownership concealment, filtered totals, pagination and
ordering, creation idempotency, and the span outcomes recorded for collection
and command requests.
"""

import dataclasses as dc
import datetime as dt
import typing as typ
import uuid

import httpx
import pytest

from episodic.api import create_app
from episodic.canonical.domain import GenerationRun, GenerationRunStatus
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.observability import RecordingTracer
from tests.canonical_storage._generation_run_support import (
    GenerationRunFixture,
    make_generation_run,
    persist_generation_run_prerequisites,
)
from tests.fixtures.api import build_api_dependencies
from tests.fixtures.generation_run_api import HeaderPrincipalAuthorization

if typ.TYPE_CHECKING:
    from httpx._transports.asgi import _ASGIApp
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

NOW = dt.datetime(2026, 7, 1, 9, 0, tzinfo=dt.UTC)
PRINCIPAL_A = {"Authorization": "Bearer principal-a"}
PRINCIPAL_B = {"Authorization": "Bearer principal-b"}


def _run(
    *,
    episode_id: uuid.UUID,
    actor: str,
    status: GenerationRunStatus = GenerationRunStatus.PENDING,
    created_at: dt.datetime = NOW,
) -> GenerationRun:
    """Build one persisted run with an explicit actor and creation instant."""
    run = make_generation_run(
        GenerationRunFixture(episode_id=episode_id, created_at=created_at)
    )
    return dc.replace(
        run,
        actor=actor,
        status=status,
        ended_at=None if not status.is_terminal() else created_at,
    )


async def _seed_runs(
    session_factory: async_sessionmaker[AsyncSession],
    *runs: GenerationRun,
) -> None:
    """Persist the referenced episodes and jobs, then the runs themselves."""
    await persist_generation_run_prerequisites(session_factory, *runs)
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        for run in runs:
            await uow.generation_runs.create_run(run)
        await uow.commit()


def _client(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tracer: RecordingTracer | None = None,
) -> httpx.AsyncClient:
    """Build an ASGI client with the header-principal authorization fake."""
    dependencies = dc.replace(
        build_api_dependencies(session_factory),
        authorization=HeaderPrincipalAuthorization(),
        tracer=tracer,
    )
    transport = httpx.ASGITransport(app=typ.cast("_ASGIApp", create_app(dependencies)))
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


def _item_ids(response: httpx.Response) -> list[str]:
    """Return the ordered item identifiers from a collection response."""
    return [item["id"] for item in response.json()["items"]]


@pytest.mark.asyncio
async def test_owner_sees_initial_pending_and_failed_runs_but_not_foreign_runs(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Collection ownership comes from run history, not the success pointer."""
    episode_id = uuid.uuid7()
    pending = _run(episode_id=episode_id, actor="principal-a")
    failed = _run(
        episode_id=episode_id,
        actor="principal-a",
        status=GenerationRunStatus.FAILED,
        created_at=NOW + dt.timedelta(seconds=1),
    )
    foreign = _run(
        episode_id=episode_id,
        actor="principal-b",
        created_at=NOW + dt.timedelta(seconds=2),
    )
    other_episode = _run(
        episode_id=uuid.uuid7(),
        actor="principal-a",
        created_at=NOW + dt.timedelta(seconds=3),
    )
    await _seed_runs(session_factory, pending, failed, foreign, other_episode)

    async with _client(session_factory) as client:
        response = await client.get(
            f"/v1/episodes/{episode_id}/generation-runs",
            headers=PRINCIPAL_A,
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert _item_ids(response) == [str(pending.id), str(failed.id)], body
    assert body["limit"] == 20, body
    assert body["offset"] == 0, body
    assert body["total"] == 2, body


@pytest.mark.asyncio
async def test_collection_is_concealed_from_principals_without_runs(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Another principal and an absent episode receive the same 404."""
    episode_id = uuid.uuid7()
    await _seed_runs(session_factory, _run(episode_id=episode_id, actor="principal-a"))

    async with _client(session_factory) as client:
        foreign = await client.get(
            f"/v1/episodes/{episode_id}/generation-runs",
            headers=PRINCIPAL_B,
        )
        missing = await client.get(
            f"/v1/episodes/{uuid.uuid7()}/generation-runs",
            headers=PRINCIPAL_A,
        )

    assert foreign.status_code == 404, foreign.text
    assert missing.status_code == 404, missing.text
    assert (
        set(foreign.json())
        == set(missing.json())
        == {
            "code",
            "message",
            "details",
        }
    ), (foreign.json(), missing.json())
    assert foreign.json()["code"] == missing.json()["code"], (
        foreign.json(),
        missing.json(),
    )
    assert foreign.json()["code"] == "episode_generation_runs_not_found", foreign.json()
    assert foreign.json()["details"] == {"episode_id": str(episode_id)}, foreign.json()


@pytest.mark.asyncio
async def test_status_filter_and_page_bounds_apply_after_ownership(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Filtered pages report the filtered total, including beyond the end."""
    episode_id = uuid.uuid7()
    pending = _run(episode_id=episode_id, actor="principal-a")
    failed = _run(
        episode_id=episode_id,
        actor="principal-a",
        status=GenerationRunStatus.FAILED,
        created_at=NOW + dt.timedelta(seconds=1),
    )
    await _seed_runs(session_factory, pending, failed)

    async with _client(session_factory) as client:
        endpoint = f"/v1/episodes/{episode_id}/generation-runs"
        filtered = await client.get(
            endpoint, headers=PRINCIPAL_A, params={"status": "failed"}
        )
        empty = await client.get(
            endpoint, headers=PRINCIPAL_A, params={"status": "succeeded"}
        )
        beyond = await client.get(endpoint, headers=PRINCIPAL_A, params={"offset": 5})

    assert filtered.status_code == 200, filtered.text
    assert _item_ids(filtered) == [str(failed.id)], filtered.json()
    assert filtered.json()["total"] == 1, filtered.json()
    assert empty.status_code == 200, empty.text
    assert empty.json()["items"] == [], empty.json()
    assert empty.json()["total"] == 0, empty.json()
    assert beyond.status_code == 200, beyond.text
    assert beyond.json()["items"] == [], beyond.json()
    assert beyond.json()["total"] == 2, beyond.json()


@pytest.mark.asyncio
async def test_equal_creation_times_order_by_run_identifier(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Timestamp ties keep one deterministic order across reads."""
    episode_id = uuid.uuid7()
    runs = [
        _run(episode_id=episode_id, actor="principal-a"),
        _run(episode_id=episode_id, actor="principal-a"),
        _run(episode_id=episode_id, actor="principal-a"),
    ]
    await _seed_runs(session_factory, *runs)
    expected = [str(run.id) for run in sorted(runs, key=lambda run: run.id)]

    async with _client(session_factory) as client:
        first = await client.get(
            f"/v1/episodes/{episode_id}/generation-runs", headers=PRINCIPAL_A
        )
        second = await client.get(
            f"/v1/episodes/{episode_id}/generation-runs",
            headers=PRINCIPAL_A,
            params={"limit": 1, "offset": 1},
        )

    assert _item_ids(first) == expected, first.json()
    assert _item_ids(second) == expected[1:2], second.json()


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"limit": "0"}, "limit"),
        ({"limit": "101"}, "limit"),
        ({"limit": "many"}, "limit"),
        ({"offset": "-1"}, "offset"),
        ({"status": "unknown"}, "status"),
    ],
)
@pytest.mark.asyncio
async def test_collection_rejects_invalid_query_parameters(
    session_factory: async_sessionmaker[AsyncSession],
    params: dict[str, str],
    field: str,
) -> None:
    """Bounded pagination and enum parsing use the structured error envelope."""
    episode_id = uuid.uuid7()
    await _seed_runs(session_factory, _run(episode_id=episode_id, actor="principal-a"))

    async with _client(session_factory) as client:
        response = await client.get(
            f"/v1/episodes/{episode_id}/generation-runs",
            headers=PRINCIPAL_A,
            params=params,
        )

    assert response.status_code == 400, response.text
    payload = response.json()
    assert payload["code"] == "validation_error", payload
    assert payload["details"]["field"] == field, payload


@pytest.mark.asyncio
async def test_collection_rejects_an_invalid_episode_identifier(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A malformed path identifier is a 400, before any ownership lookup."""
    async with _client(session_factory) as client:
        response = await client.get(
            "/v1/episodes/not-a-uuid/generation-runs",
            headers=PRINCIPAL_A,
        )

    assert response.status_code == 400, response.text
    assert response.json()["details"]["field"] == "episode_id", response.json()


@pytest.mark.asyncio
async def test_collection_traces_success_and_not_found_outcomes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Collection spans carry bounded operation and outcome attributes."""
    episode_id = uuid.uuid7()
    await _seed_runs(session_factory, _run(episode_id=episode_id, actor="principal-a"))
    tracer = RecordingTracer()

    async with _client(session_factory, tracer=tracer) as client:
        accepted = await client.get(
            f"/v1/episodes/{episode_id}/generation-runs", headers=PRINCIPAL_A
        )
        concealed = await client.get(
            f"/v1/episodes/{episode_id}/generation-runs", headers=PRINCIPAL_B
        )

    assert accepted.status_code == 200, accepted.text
    assert concealed.status_code == 404, concealed.text
    outcomes = [span.attributes["outcome"] for span in tracer.spans]
    assert outcomes == ["success", "not_found"], tracer.spans
    assert all(
        span.attributes["operation"] == "generation_run.episode_collection"
        for span in tracer.spans
    ), tracer.spans

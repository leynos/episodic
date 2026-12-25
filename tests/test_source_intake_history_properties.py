"""Property tests for replayed and conflicting source-intake request histories.

Generated histories post bodies under a few idempotency keys to the ingestion
job, source-attachment and upload routes, using the client in
``tests.test_source_intake_api_contract_support``. The first body for a key must
replay HTTP 201 with the same resource, and a different body must return HTTP 409
``idempotency_conflict``. Persisted resources must match the first accepted one
per key, read from the list endpoints or from ``UploadRecord`` rows for uploads.
The py-pglite ``session_factory`` skips these tests under
``EPISODIC_TEST_DB=sqlite``.
"""

import collections.abc as cabc  # ruff: ignore[typing-only-standard-library-import] - Hypothesis evaluates annotations during collection.
import dataclasses as dc
import uuid
from pathlib import Path  # ruff: ignore[typing-only-standard-library-import] - Hypothesis evaluates annotations during collection.

import httpx  # ruff: ignore[typing-only-third-party-import] - Hypothesis evaluates annotations during collection.
import pytest
import sqlalchemy as sa
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker  # ruff: ignore[typing-only-third-party-import] - Hypothesis evaluates annotations during collection.

from episodic.canonical.storage.source_intake_models import UploadRecord
from tests.test_source_intake_api_contract_support import (
    _create_ingestion_job,
    _create_series_profile,
    _post_attach_source,
    _post_text_upload,
    _source_intake_client,
    _source_uri_payload,
)


@dc.dataclass(frozen=True, slots=True)
class _Route:
    """One creation route: how to call it and what it has persisted."""

    post: cabc.Callable[[str, int], cabc.Awaitable[httpx.Response]]
    persisted_ids: cabc.Callable[[], cabc.Awaitable[list[str]]]


async def _listed_ids(client: httpx.AsyncClient, *paths: str) -> list[str]:
    """Return the resource identifiers listed by the given collections."""
    responses = [await client.get(path) for path in paths]
    return [item["id"] for page in responses for item in page.json()["items"]]


async def _job_route(
    client: httpx.AsyncClient, _factory: async_sessionmaker[AsyncSession]
) -> _Route:
    """Create jobs whose two bodies name different series profiles."""
    profiles = [await _create_series_profile(client) for _ in range(2)]

    async def post(key: str, body: int) -> httpx.Response:
        """Create a job for one of the two profiles."""
        return await client.post(
            "/v1/ingestion-jobs",
            headers={"Idempotency-Key": key},
            json={"series_profile_id": profiles[body]},
        )

    paths = [f"/v1/ingestion-jobs?series_profile_id={item}" for item in profiles]
    return _Route(post, lambda: _listed_ids(client, *paths))


async def _source_route(
    client: httpx.AsyncClient, _factory: async_sessionmaker[AsyncSession]
) -> _Route:
    """Attach one of two source bodies to a single job."""
    job_id = await _create_ingestion_job(client, await _create_series_profile(client))

    async def post(key: str, body: int) -> httpx.Response:
        """Attach one of the two source bodies."""
        payload = {**_source_uri_payload(), "metadata": {"body": body}}
        return await _post_attach_source(
            client, job_id, idempotency_key=key, payload=payload
        )

    path = f"/v1/ingestion-jobs/{job_id}/sources"
    return _Route(post, lambda: _listed_ids(client, path))


async def _upload_route(
    client: httpx.AsyncClient, factory: async_sessionmaker[AsyncSession]
) -> _Route:
    """Upload one of two documents, ignoring uploads from earlier examples."""

    async def upload_ids() -> set[str]:
        """Return every persisted upload identifier."""
        async with factory() as session:
            return {
                str(item) for item in await session.scalars(sa.select(UploadRecord.id))
            }

    existing = await upload_ids()

    async def post(key: str, body: int) -> httpx.Response:
        """Upload one of the two documents."""
        return await _post_text_upload(client, key=key, payload=f"body {body}".encode())

    async def persisted_ids() -> list[str]:
        """Return only the uploads made by this example."""
        return list(await upload_ids() - existing)

    return _Route(post, persisted_ids)


@pytest.mark.asyncio
@pytest.mark.hypothesis
@pytest.mark.parametrize(
    "build_route",
    [_job_route, _source_route, _upload_route],
    ids=("ingestion-job", "source-attachment", "upload"),
)
@settings(
    deadline=None,
    max_examples=20,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@example(history=[(0, 0), (0, 0), (0, 1), (0, 0), (1, 1)])
@given(
    history=st.lists(
        st.tuples(st.integers(min_value=0, max_value=3), st.integers(0, 1)),
        min_size=2,
        max_size=12,
    )
)
async def test_request_history_preserves_first_request_for_each_key(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    build_route: cabc.Callable[
        [httpx.AsyncClient, async_sessionmaker[AsyncSession]],
        cabc.Awaitable[_Route],
    ],
    history: list[tuple[int, int]],
) -> None:
    """Replays return the first resource and conflicting bodies return HTTP 409."""
    # Each generated history gets its own key namespace and resources.
    namespace = uuid.uuid4()
    completed: dict[int, tuple[int, dict[str, object]]] = {}
    async with _source_intake_client(session_factory, tmp_path) as client:
        route = await build_route(client, session_factory)
        for key_slot, body in history:
            response = await route.post(f"{namespace}-{key_slot}", body)
            first_body, _ = completed.get(key_slot, (body, None))
            if first_body != body:
                assert response.status_code == 409, response.text
                assert response.json()["code"] == "idempotency_conflict", response.text
                continue

            assert response.status_code == 201, response.text
            _, resource = completed.setdefault(key_slot, (body, response.json()))
            assert response.json() == resource, response.text

        persisted = await route.persisted_ids()

    expected = sorted(str(resource["id"]) for _, resource in completed.values())
    assert sorted(persisted) == expected, persisted

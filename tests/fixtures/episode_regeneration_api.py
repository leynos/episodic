"""Fixtures for episode regeneration REST tests.

The helpers seed a regenerable episode, build an authenticated ASGI client with
a recording launcher, post episode-run requests, and expire the HTTP idempotency
record so durable reuse can be exercised.
"""

import dataclasses as dc
import typing as typ

import httpx
import sqlalchemy as sa

from episodic.api import create_app
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.generation_run_models import GenerationRunRecord
from tests.fixtures.api import build_api_dependencies
from tests.fixtures.generation_run_api import HeaderPrincipalAuthorization

if typ.TYPE_CHECKING:
    import uuid

    from httpx._transports.asgi import _ASGIApp
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.api.dependencies import ApiDependencies
    from episodic.generation.launcher import GenerationRunLauncher

#: HTTP idempotency operation name for episode creation.
OPERATION = "generation_run.episode_create"
#: Stable template identifier used by the request fixtures.
TEMPLATE_ID = "018f0c2a-0000-7000-8000-000000000001"
PRINCIPAL_A = {"Authorization": "Bearer principal-a"}
PRINCIPAL_B = {"Authorization": "Bearer principal-b"}


def episode_payload(**overrides: object) -> dict[str, object]:
    """Return a valid episode regeneration request body."""
    payload: dict[str, object] = {
        "quality_mode": "draft_without_qa",
        "skip_qa_rationale": "Regenerate the existing episode.",
        "template_id": TEMPLATE_ID,
        "prompt_overrides": {"tone": "warm"},
        "budget_hints": {"max_tokens": 900},
    }
    payload.update(overrides)
    return payload


@dc.dataclass(frozen=True, slots=True)
class RegenerationInstrumentation:
    """Optional observability and offer collaborators for a test client."""

    tracer: object | None = None
    offers: object | None = None
    metrics: object | None = None


def regeneration_client(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    launcher: GenerationRunLauncher | None,
    headers: dict[str, str] | None = None,
    instrumentation: RegenerationInstrumentation | None = None,
) -> httpx.AsyncClient:
    """Build an ASGI client with the header-principal authorization fake."""
    overrides: dict[str, object] = {}
    if instrumentation is not None:
        if instrumentation.tracer is not None:
            overrides["tracer"] = instrumentation.tracer
        if instrumentation.offers is not None:
            overrides["offers"] = instrumentation.offers
        if instrumentation.metrics is not None:
            overrides["metrics"] = instrumentation.metrics
    dependencies: ApiDependencies = dc.replace(
        build_api_dependencies(session_factory),
        authorization=HeaderPrincipalAuthorization(),
        launcher=launcher,
        **overrides,
    )
    transport = httpx.ASGITransport(
        app=typ.cast("_ASGIApp", create_app(dependencies)),
        raise_app_exceptions=False,
    )
    return httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers=dict(PRINCIPAL_A if headers is None else headers),
    )


# pylint: disable-next=too-many-arguments  # Independent request fixtures.
async def post_episode_run(
    client: httpx.AsyncClient,
    episode_id: uuid.UUID,
    *,
    key: str | None = "episode-key",
    payload: dict[str, object] | None = None,
) -> httpx.Response:
    """Post one episode regeneration request as the client's principal."""
    return await client.post(
        f"/v1/episodes/{episode_id}/generation-runs",
        headers={} if key is None else {"Idempotency-Key": key},
        json=episode_payload() if payload is None else payload,
    )


async def expire_episode_record(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    key: str,
    principal: str | None = "principal-a",
) -> None:
    """Delete the HTTP idempotency record, as its 24-hour expiry would."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        record = await uow.idempotency.lookup(
            principal_id=principal,
            operation=OPERATION,
            idempotency_key=key,
        )
        assert record is not None, "the request must have stored a response record"
        await uow.idempotency.fail(record_id=record.id)
        await uow.commit()


async def run_records(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[GenerationRunRecord]:
    """Return every persisted run record in stable creation order."""
    async with session_factory() as session:
        return list(
            await session.scalars(
                sa.select(GenerationRunRecord).order_by(GenerationRunRecord.created_at)
            )
        )

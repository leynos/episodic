"""Fixtures for the review-checkpoint REST tests.

``checkpoint_client`` builds an authenticated ASGI client (optionally with a
recording tracer), and ``submit_checkpoint`` posts one review decision so tests
can focus on the resulting state and span attributes.
"""

import dataclasses as dc
import typing as typ

import httpx

from episodic.api import create_app
from tests.fixtures.api import build_api_dependencies
from tests.fixtures.generation_run_api import HeaderPrincipalAuthorization

if typ.TYPE_CHECKING:
    import uuid

    from httpx._transports.asgi import _ASGIApp
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

PRINCIPAL_A = {"Authorization": "Bearer principal-a"}
PRINCIPAL_B = {"Authorization": "Bearer principal-b"}


def checkpoint_client(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    headers: dict[str, str] | None = None,
    tracer: object | None = None,
) -> httpx.AsyncClient:
    """Build an ASGI client with the header-principal authorization fake."""
    dependencies = dc.replace(
        build_api_dependencies(session_factory),
        authorization=HeaderPrincipalAuthorization(),
        **({} if tracer is None else {"tracer": tracer}),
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


@dc.dataclass(frozen=True, slots=True)
class ReviewDecision:
    """One review action and payload for the submission helper."""

    action: str = "approve"
    payload: dict[str, object] | None = None


DEFAULT_REVIEW = ReviewDecision()


async def submit_checkpoint(
    client: httpx.AsyncClient,
    run_id: uuid.UUID,
    checkpoint_id: uuid.UUID,
    decision: ReviewDecision = DEFAULT_REVIEW,
) -> httpx.Response:
    """Submit one checkpoint response as the client's principal."""
    return await client.post(
        f"/v1/generation-runs/{run_id}/checkpoint",
        json={
            "checkpoint_id": str(checkpoint_id),
            "action": decision.action,
            "payload": (
                {"notes": "Looks good."}
                if decision.payload is None
                else decision.payload
            ),
        },
    )

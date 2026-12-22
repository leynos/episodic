"""Reusable ASGI client and request helpers for source-intake API tests."""

import contextlib
import dataclasses
import hashlib
import typing as typ

import httpx

from episodic.api import create_app
from episodic.api.authorization import (
    AuthorizationContext,
    AuthorizationDecision,
    AuthorizationResult,
)
from episodic.canonical.storage import FilesystemObjectStore
from tests.fixtures.api import build_api_dependencies

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from httpx._transports.asgi import _ASGIApp
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.observability import MetricsPort


class HeaderPrincipalAuthorization:
    """Permit requests and derive the principal from the Authorization header."""

    async def decide(self, context: AuthorizationContext) -> AuthorizationResult:
        """Return the header value as the authenticated principal."""
        principal = context.authorization_header
        return AuthorizationResult(
            decision=AuthorizationDecision.PERMIT,
            principal_id=principal,
        )


@contextlib.asynccontextmanager
async def source_intake_client(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    *,
    headers: dict[str, str] | None = None,
    metrics: MetricsPort | None = None,
) -> cabc.AsyncGenerator[httpx.AsyncClient]:
    """Yield an authenticated source-intake API client."""
    dependencies = build_api_dependencies(
        session_factory,
        authorization=HeaderPrincipalAuthorization(),
        object_store=FilesystemObjectStore(tmp_path / "objects"),
    )
    if metrics is not None:
        dependencies = dataclasses.replace(dependencies, metrics=metrics)
    transport = httpx.ASGITransport(app=typ.cast("_ASGIApp", create_app(dependencies)))
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"Authorization": "principal-a"} if headers is None else headers,
    ) as client:
        yield client


async def create_series_profile(client: httpx.AsyncClient) -> str:
    """Create a series profile through the public API and return its id."""
    response = await client.post(
        "/v1/series-profiles",
        json={
            "slug": "source-intake",
            "title": "Source Intake",
            "description": "Created for intake tests.",
            "configuration": {"tone": "clear"},
            "guardrails": {"instruction": "Keep claims sourced."},
            "actor": "api-user@example.com",
            "note": "Initial profile",
        },
    )
    assert response.status_code == 201, response.text
    return typ.cast("str", response.json()["id"])


@dataclasses.dataclass(frozen=True, slots=True, kw_only=True)
class TextUploadRequest:
    """Describe a deterministic text-upload multipart request."""

    key: str
    payload: bytes
    authorization: str | None = None
    metadata: str | None = None


async def post_text_upload(
    client: httpx.AsyncClient,
    request: TextUploadRequest,
) -> httpx.Response:
    """Post a text upload with a deterministic multipart shape."""
    headers = {"Idempotency-Key": request.key}
    if request.authorization is not None:
        headers["Authorization"] = request.authorization
    files: dict[
        str,
        tuple[str, bytes, str] | tuple[None, str] | tuple[None, str, str],
    ] = {
        "file": ("source.txt", request.payload, "text/plain"),
        "content_type": (None, "text/plain"),
        "declared_size": (None, str(len(request.payload))),
        "declared_sha256": (None, hashlib.sha256(request.payload).hexdigest()),
    }
    if request.metadata is not None:
        files["metadata"] = (None, request.metadata, "application/json")
    return await client.post("/v1/uploads", headers=headers, files=files)

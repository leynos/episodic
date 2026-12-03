"""Trace coverage for upload creation, replay, and failure."""

import typing as typ

import pytest

from episodic.api import ApiDependencies
from episodic.canonical.storage import FilesystemObjectStore, SqlAlchemyUnitOfWork
from episodic.canonical.storage.uow import UnitOfWorkRuntime
from episodic.observability import RecordingTracer
from tests.fixtures.api import api_async_client
from tests.test_source_intake_api import HeaderPrincipalAuthorization

if typ.TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@pytest.mark.asyncio
async def test_upload_and_replay_trace_decisions(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """A public upload traces every phase and a replay skips all upload work."""
    tracer = RecordingTracer()
    dependencies = ApiDependencies(
        uow_factory=lambda: SqlAlchemyUnitOfWork(
            session_factory, runtime=UnitOfWorkRuntime(tracer=tracer)
        ),
        authorization=HeaderPrincipalAuthorization(),
        object_store=FilesystemObjectStore(tmp_path),
        tracer=tracer,
    )
    async with api_async_client(dependencies) as client:
        for payload, status in ((b"hello", 201), (b"hello", 201), (b"other", 409)):
            response = await client.post(
                "/v1/uploads",
                headers={
                    "Authorization": "private-principal",
                    "Idempotency-Key": "private-key",
                },
                files={"file": ("private-filename", payload, "text/plain")},
                data={"content_type": "text/plain", "declared_size": "5"},
            )
            assert response.status_code == status, response.text

    expected_spans = [
        ("source_intake.idempotency.request", "acquired"),
        ("source_intake.idempotency.acquire", "acquired"),
        ("source_intake.idempotency.insert_in_flight", "inserted"),
        ("source_intake.upload.register", "ready"),
        ("source_intake.upload.commit_pending", "pending_committed"),
        ("source_intake.object_store.put", "object_stored"),
        ("source_intake.upload.commit_ready", "ready"),
        ("source_intake.idempotency.request", "replay"),
        ("source_intake.idempotency.acquire", "replay"),
        ("source_intake.idempotency.request", "conflict"),
        ("source_intake.idempotency.acquire", "conflict"),
    ]
    recorded_spans = [(span.name, span.attributes["outcome"]) for span in tracer.spans]
    assert recorded_spans == expected_spans, (
        "expected ordered upload and idempotency spans"
    )
    for span in tracer.spans:
        assert span.is_completed, f"{span.name} should be closed"
        assert span.attributes == {
            "operation": span.name,
            "outcome": span.attributes["outcome"],
        }, f"{span.name} should carry only bounded attributes"

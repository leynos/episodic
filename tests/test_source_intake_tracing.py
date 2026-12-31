"""Telemetry coverage for upload creation, replay, and interruption.

These check the ordered ``source_intake.*`` spans for a ``POST /v1/uploads``
that replays and then conflicts, for a duplicate sent while the first request is
in flight, for a lost claim race, and for a cancelled object-store write. They
also check that the ingestion-job and source routes trace their requests. The
replay test also checks that the route reports upload metrics to its configured
sink. They use ``RecordingTracer`` on the py-pglite ``session_factory``
(skipped under ``EPISODIC_TEST_DB=sqlite``). Every span must close and carry
only ``operation`` and ``outcome``, so no principal, key or filename reaches a
trace.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import typing as typ

import pytest

from episodic.api import ApiDependencies
from episodic.canonical.idempotency import IdempotencyAcquireRequest, InFlight
from episodic.canonical.source_intake_runtime import source_intake_runtime
from episodic.canonical.source_intake_types import UploadBytesRequest
from episodic.canonical.source_intake_uploads import register_upload
from episodic.canonical.storage import FilesystemObjectStore, SqlAlchemyUnitOfWork
from episodic.canonical.storage.source_intake_repositories import (
    SqlAlchemyIdempotencyStore,
)
from episodic.canonical.storage.source_intake_repository_runtime import (
    source_intake_storage_runtime,
)
from episodic.canonical.storage.uow import UnitOfWorkRuntime
from episodic.generation.episode_run_commands import RunOfferRegistry
from episodic.observability import RecordingTracer
from tests.fixtures.api import api_async_client
from tests.fixtures.source_intake_api import (
    HeaderPrincipalAuthorization,
    create_series_profile,
)
from tests.generation_run_claim_support import RecordingMetrics

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    import httpx
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.object_store import StoredObject
    from episodic.canonical.storage.source_intake_models import IdempotencyRecordModel
    from episodic.observability import MetricsPort


def _traced_dependencies(
    session_factory: async_sessionmaker[AsyncSession],
    object_store: FilesystemObjectStore,
    tracer: RecordingTracer,
    metrics: MetricsPort,
) -> ApiDependencies:
    """Build API dependencies that report to the given sinks."""
    return ApiDependencies(
        uow_factory=lambda: SqlAlchemyUnitOfWork(
            session_factory, runtime=UnitOfWorkRuntime(tracer=tracer)
        ),
        authorization=HeaderPrincipalAuthorization(),
        object_store=object_store,
        offers=RunOfferRegistry(),
        tracer=tracer,
        metrics=metrics,
    )


async def _post_upload(client: httpx.AsyncClient, payload: bytes) -> httpx.Response:
    """Post one upload under a fixed principal and idempotency key."""
    return await client.post(
        "/v1/uploads",
        headers={
            "Authorization": "private-principal",
            "Idempotency-Key": "private-key",
        },
        files={"file": ("private-filename", payload, "text/plain")},
        data={"content_type": "text/plain", "declared_size": "5"},
    )


def _assert_upload_counters(metrics: RecordingMetrics) -> None:
    """Check the counts for an upload, its replay, and a conflicting retry."""
    source_counters = [
        entry
        for entry in metrics.counters
        if not entry[0].startswith("http.request_correlation.")
    ]
    claim, *uploads, replay, conflict = source_counters
    assert uploads == [
        ("source_intake_upload_events_total", {"event": event})
        for event in ("pending_committed", "object_stored", "ready")
    ], "expected the route to report upload events to its configured sink"
    assert [claim, replay, conflict] == [
        (
            "source_intake_idempotency_outcomes_total",
            {"operation": "upload.create", "outcome": outcome},
        )
        for outcome in ("acquired", "replay", "conflict")
    ], "expected the route to count each claim outcome in the same sink"


@pytest.mark.asyncio
async def test_upload_and_replay_trace_decisions(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """A public upload traces every phase and a replay skips all upload work."""
    tracer = RecordingTracer()
    metrics = RecordingMetrics()
    dependencies = _traced_dependencies(
        session_factory, FilesystemObjectStore(tmp_path), tracer, metrics
    )
    async with api_async_client(dependencies) as client:
        for payload, status in ((b"hello", 201), (b"hello", 201), (b"other", 409)):
            response = await _post_upload(client, payload)
            assert response.status_code == status, response.text

    _assert_upload_counters(metrics)
    assert [(name, labels) for name, _, labels in metrics.latencies] == [
        ("source_intake_upload_register_latency_ms", {"outcome": "ready"})
    ], "expected the registration latency in the configured sink"
    request = "source_intake.idempotency.request"
    acquire = "source_intake.idempotency.acquire"
    register = "source_intake.upload.register"
    expected_spans = [
        (request, "acquired", None),
        (acquire, "acquired", request),
        ("source_intake.idempotency.insert_in_flight", "inserted", acquire),
        (register, "ready", request),
        ("source_intake.upload.commit_pending", "pending_committed", register),
        ("source_intake.object_store.put", "object_stored", register),
        ("source_intake.upload.commit_ready", "ready", register),
        (request, "replay", None),
        (acquire, "replay", request),
        (request, "conflict", None),
        (acquire, "conflict", request),
    ]
    recorded_spans = [
        (span.name, span.attributes["outcome"], span.parent and span.parent.name)
        for span in tracer.spans
    ]
    assert recorded_spans == expected_spans, (
        "expected ordered upload and idempotency spans, each inside its caller's"
    )
    for span in tracer.spans:
        assert span.is_completed, f"{span.name} should be closed"
        assert span.attributes == {
            "operation": span.name,
            "outcome": span.attributes["outcome"],
        }, f"{span.name} should carry only bounded attributes"


@pytest.mark.asyncio
async def test_job_and_source_routes_trace_their_requests(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Both ingestion routes report a request span to the configured tracer."""
    tracer = RecordingTracer()
    dependencies = _traced_dependencies(
        session_factory, FilesystemObjectStore(tmp_path), tracer, RecordingMetrics()
    )
    async with api_async_client(dependencies) as client:
        client.headers["Authorization"] = "private-principal"
        profile_id = await create_series_profile(client)
        tracer.spans.clear()
        job = await client.post(
            "/v1/ingestion-jobs",
            headers={"Idempotency-Key": "job-key"},
            json={"series_profile_id": profile_id, "target_episode_id": None},
        )
        assert job.status_code == 201, job.text
        job_spans = list(tracer.spans)
        tracer.spans.clear()
        source = await client.post(
            f"/v1/ingestion-jobs/{job.json()['id']}/sources",
            headers={"Idempotency-Key": "source-key"},
            json={
                "type": "source_uri",
                "source_uri": "https://example.com/source",
                "source_type": "research_paper",
                "weight": 1.0,
                "metadata": {},
            },
        )
        assert source.status_code == 201, source.text

    for route, spans in (("job", job_spans), ("source", tracer.spans)):
        requests = [
            span.attributes["outcome"]
            for span in spans
            if span.name == "source_intake.idempotency.request"
        ]
        assert requests == ["acquired"], f"expected one {route} request span"
        assert all(span.is_completed for span in spans), f"expected closed {route}"


class _DuplicatingObjectStore(FilesystemObjectStore):
    """Object store that runs a duplicate request while a write is pending."""

    during_write: cabc.Callable[[], cabc.Awaitable[None]]

    async def put(
        self,
        key: str,
        stream: cabc.AsyncIterator[bytes],
        *,
        max_bytes: int,
        precomputed_sha256: str | None = None,
    ) -> StoredObject:
        """Send the duplicate, then store the bytes."""
        await self.during_write()
        return await super().put(
            key,
            stream,
            max_bytes=max_bytes,
            precomputed_sha256=precomputed_sha256,
        )


@pytest.mark.asyncio
async def test_duplicate_of_a_running_upload_traces_in_flight(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """A retry sent before the first request completes reports ``in_flight``."""
    tracer = RecordingTracer()
    object_store = _DuplicatingObjectStore(tmp_path)
    duplicates: list[httpx.Response] = []
    dependencies = _traced_dependencies(
        session_factory, object_store, tracer, RecordingMetrics()
    )
    async with api_async_client(dependencies) as client:

        async def send_duplicate() -> None:
            """Repeat the upload while its claim is still held."""
            duplicates.append(await _post_upload(client, b"hello"))

        object_store.during_write = send_duplicate
        first = await _post_upload(client, b"hello")

    assert first.status_code == 201, first.text
    assert [response.status_code for response in duplicates] == [409], duplicates
    assert duplicates[0].json()["code"] == "idempotency_in_progress", (
        "expected the duplicate to see the held claim"
    )
    recorded_spans = [(span.name, span.attributes["outcome"]) for span in tracer.spans]
    assert recorded_spans[-3:-1] == [
        ("source_intake.idempotency.request", "in_flight"),
        ("source_intake.idempotency.acquire", "in_flight"),
    ], f"expected in-flight spans before the final commit, got {recorded_spans}"
    assert all(span.is_completed for span in tracer.spans), "expected closed spans"


class _LateWinnerStore(SqlAlchemyIdempotencyStore):
    """Store whose first lookup misses a row, as if it committed just after."""

    _has_missed = False

    async def _get_record(
        self,
        *,
        principal_id: str | None,
        operation: str,
        idempotency_key: str,
    ) -> IdempotencyRecordModel | None:
        """Hide the winning row once, then look it up normally."""
        if not self._has_missed:
            self._has_missed = True
            return None
        return await super()._get_record(
            principal_id=principal_id,
            operation=operation,
            idempotency_key=idempotency_key,
        )


@pytest.mark.asyncio
async def test_lost_claim_race_traces_the_existing_record(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An insert that loses to another claim reports the row it found."""
    tracer = RecordingTracer()
    request = IdempotencyAcquireRequest(
        principal_id="private-principal",
        operation="upload.create",
        idempotency_key="private-key",
        body_hash="body-hash",
        expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1),
    )
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.idempotency.acquire(request=request)
        await uow.commit()

    async with session_factory() as session:
        store = _LateWinnerStore(
            session, runtime=source_intake_storage_runtime(None, tracer=tracer)
        )
        outcome = await store.acquire(request=request)

    assert isinstance(outcome, InFlight), "expected the winner's claim"
    recorded_spans = [(span.name, span.attributes["outcome"]) for span in tracer.spans]
    assert recorded_spans == [
        ("source_intake.idempotency.acquire", "in_flight"),
        ("source_intake.idempotency.insert_in_flight", "existing_record"),
    ], "expected the lost insert and the outcome it led to"


class _CancellingObjectStore(FilesystemObjectStore):
    """Object store whose write is cancelled while in progress."""

    async def put(self, *args: object, **kwargs: object) -> typ.NoReturn:
        """Cancel the write instead of storing anything."""
        await asyncio.sleep(0)
        raise asyncio.CancelledError


@pytest.mark.asyncio
async def test_cancelled_upload_closes_its_spans_as_cancelled(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """Cancellation inside a phase closes that span and the enclosing one."""
    tracer = RecordingTracer()
    payload = b"cancelled upload\n"

    with pytest.raises(asyncio.CancelledError):
        await register_upload(
            lambda: SqlAlchemyUnitOfWork(session_factory),
            _CancellingObjectStore(tmp_path),
            UploadBytesRequest(
                owner_principal_id="private-principal",
                content_type="text/plain",
                declared_size=len(payload),
                declared_sha256=None,
                payload=payload,
                max_bytes=1024,
                metadata={},
            ),
            runtime=dc.replace(source_intake_runtime(None), tracer=tracer),
        )

    recorded_spans = [(span.name, span.attributes["outcome"]) for span in tracer.spans]
    assert recorded_spans == [
        ("source_intake.upload.register", "cancelled"),
        ("source_intake.upload.commit_pending", "pending_committed"),
        ("source_intake.object_store.put", "cancelled"),
    ], "expected the interrupted phase and its parent to report cancellation"
    assert all(span.is_completed for span in tracer.spans), "expected closed spans"

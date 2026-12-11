"""HTTP-level cancellation release tests for source-intake claims."""

import asyncio
import dataclasses
import typing as typ

import pytest

from episodic.api import source_idempotency as source_idempotency_module
from episodic.api.resources import source_intake as source_intake_resources
from episodic.logging import get_logger
from tests.fixtures.source_intake_api import (
    TextUploadRequest,
    create_series_profile,
    post_text_upload,
    source_intake_client,
)
from tests.log_record_support import collect_log_records, wait_for_message

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.api.source_idempotency import (
        IdempotencyContext,
        IdempotentResponse,
    )
    from episodic.api.types import UowFactory

_RELEASE_COUNTER = "source_intake_idempotency_release_total"


class _RecordingMetrics:
    """Record bounded counter increments for assertions."""

    def __init__(self) -> None:
        """Start with no recorded counters."""
        self.counters: list[tuple[str, dict[str, str]]] = []

    def increment_counter(
        self,
        name: str,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Keep one increment with a copied label mapping."""
        self.counters.append((name, dict(labels)))

    def observe_latency_ms(
        self,
        name: str,
        value: float,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Accept latency observations without keeping them."""
        _ = (name, value, labels)


def _fail_once(
    real: cabc.Callable[..., cabc.Awaitable[object]],
    error_type: type[BaseException],
) -> cabc.Callable[..., cabc.Awaitable[object]]:
    """Return a service stub that raises once, then delegates."""
    has_failed = False

    async def wrapper(*args: object, **kwargs: object) -> object:
        """Raise once, then delegate to the real service."""
        nonlocal has_failed
        if not has_failed:
            has_failed = True
            raise error_type("boom")
        return await real(*args, **kwargs)

    return wrapper


def _fail_first_service(
    name: str,
    error_type: type[BaseException],
) -> cabc.Callable[..., cabc.Awaitable[object]]:
    """Wrap one route service so its first call raises *error_type*."""
    real = typ.cast(
        "cabc.Callable[..., cabc.Awaitable[object]]",
        getattr(source_intake_resources, name),
    )
    return _fail_once(real, error_type)


def _remove_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the route to run without the cancellation opt-in."""
    real_run = source_intake_resources.run_idempotent

    async def run_without_opt_in(
        uow_factory: UowFactory,
        *,
        context: IdempotencyContext,
        work: cabc.Callable[[], cabc.Awaitable[IdempotentResponse]],
        precondition: cabc.Callable[[], object] | None = None,
    ) -> IdempotentResponse:
        """Run the route with the opt-in removed from its context."""
        return await real_run(
            uow_factory,
            context=dataclasses.replace(context, fail_on_cancellation=False),
            work=work,
            precondition=precondition,
        )

    monkeypatch.setattr(
        source_intake_resources,
        "run_idempotent",
        run_without_opt_in,
    )


@pytest.mark.asyncio
async def test_cancelled_upload_releases_claim_for_retry(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled upload releases its claim, logs the release, and can retry."""
    metrics = _RecordingMetrics()
    monkeypatch.setattr(
        source_intake_resources,
        "register_upload",
        _fail_first_service("register_upload", asyncio.CancelledError),
    )
    request = TextUploadRequest(key="cancel-upload-key", payload=b"hello\n")
    logger_name = "episodic.api.source_idempotency.cancellation_test"
    monkeypatch.setattr(
        source_idempotency_module,
        "logger",
        get_logger(logger_name),
    )

    with collect_log_records(logger_name) as records:
        async with source_intake_client(
            session_factory, tmp_path, metrics=metrics
        ) as client:
            with pytest.raises(asyncio.CancelledError):
                await post_text_upload(client, request)
            retry = await post_text_upload(client, request)

    assert retry.status_code == 201, retry.text
    assert (
        _RELEASE_COUNTER,
        {"operation": "upload.create", "reason": "cancelled"},
    ) in metrics.counters, metrics.counters
    assert wait_for_message(
        records,
        "source_intake_idempotency_claim_released",
        timeout_seconds=5.0,
    ), records.messages


@pytest.mark.asyncio
async def test_failed_upload_records_release_and_retries(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-cancellation failure releases its claim and the retry succeeds."""
    metrics = _RecordingMetrics()
    monkeypatch.setattr(
        source_intake_resources,
        "register_upload",
        _fail_first_service("register_upload", RuntimeError),
    )
    request = TextUploadRequest(key="failed-upload-key", payload=b"hello\n")
    logger_name = "episodic.api.source_idempotency.failed_test"
    monkeypatch.setattr(
        source_idempotency_module,
        "logger",
        get_logger(logger_name),
    )

    with collect_log_records(logger_name) as records:
        async with source_intake_client(
            session_factory, tmp_path, metrics=metrics
        ) as client:
            failed = await post_text_upload(client, request)
            retry = await post_text_upload(client, request)

    assert failed.status_code == 500, failed.text
    assert retry.status_code == 201, retry.text
    assert (
        _RELEASE_COUNTER,
        {"operation": "upload.create", "reason": "failed"},
    ) in metrics.counters, metrics.counters
    assert wait_for_message(
        records,
        "source_intake_idempotency_claim_released",
        timeout_seconds=5.0,
    ), records.messages


@pytest.mark.asyncio
async def test_cancelled_job_creation_releases_claim_for_retry(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled ingestion-job creation releases its claim and can retry."""
    metrics = _RecordingMetrics()
    monkeypatch.setattr(
        source_intake_resources,
        "create_ingestion_job",
        _fail_first_service("create_ingestion_job", asyncio.CancelledError),
    )
    async with source_intake_client(
        session_factory, tmp_path, metrics=metrics
    ) as client:
        profile_id = await create_series_profile(client)
        body = {"series_profile_id": profile_id, "target_episode_id": None}
        headers = {"Idempotency-Key": "cancel-job-key"}
        with pytest.raises(asyncio.CancelledError):
            await client.post("/v1/ingestion-jobs", headers=headers, json=body)
        retry = await client.post("/v1/ingestion-jobs", headers=headers, json=body)

    assert retry.status_code == 201, retry.text
    assert (
        _RELEASE_COUNTER,
        {"operation": "ingestion_job.create", "reason": "cancelled"},
    ) in metrics.counters, metrics.counters


@pytest.mark.asyncio
async def test_cancelled_source_attachment_releases_claim_for_retry(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled source attachment releases its claim and can retry."""
    metrics = _RecordingMetrics()
    monkeypatch.setattr(
        source_intake_resources,
        "attach_source_to_ingestion_job",
        _fail_first_service("attach_source_to_ingestion_job", asyncio.CancelledError),
    )
    body = {
        "type": "source_uri",
        "source_uri": "https://example.com/source.txt",
        "source_type": "research_paper",
        "weight": 1.0,
        "metadata": {"language": "en"},
    }

    async with source_intake_client(
        session_factory, tmp_path, metrics=metrics
    ) as client:
        profile_id = await create_series_profile(client)
        job = await client.post(
            "/v1/ingestion-jobs",
            headers={"Idempotency-Key": "setup-job-key"},
            json={"series_profile_id": profile_id, "target_episode_id": None},
        )
        assert job.status_code == 201, job.text
        url = f"/v1/ingestion-jobs/{job.json()['id']}/sources"
        headers = {"Idempotency-Key": "cancel-source-key"}
        with pytest.raises(asyncio.CancelledError):
            await client.post(url, headers=headers, json=body)
        retry = await client.post(url, headers=headers, json=body)

    assert retry.status_code == 201, retry.text
    assert (
        _RELEASE_COUNTER,
        {"operation": "ingestion_job.source.attach", "reason": "cancelled"},
    ) in metrics.counters, metrics.counters


@pytest.mark.asyncio
async def test_cancelled_upload_keeps_claim_without_opt_in(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the opt-in the same-key retry still sees an in-flight claim."""
    monkeypatch.setattr(
        source_intake_resources,
        "register_upload",
        _fail_first_service("register_upload", asyncio.CancelledError),
    )
    _remove_opt_in(monkeypatch)
    request = TextUploadRequest(key="keep-claim-key", payload=b"hello\n")

    async with source_intake_client(session_factory, tmp_path) as client:
        with pytest.raises(asyncio.CancelledError):
            await post_text_upload(client, request)
        retry = await post_text_upload(client, request)

    assert retry.status_code == 409, retry.text
    assert retry.json()["code"] == "idempotency_in_progress", retry.text

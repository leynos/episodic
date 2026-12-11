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

    import httpx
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


def _commit_then_cancel(
    real: cabc.Callable[..., cabc.Awaitable[object]],
) -> cabc.Callable[..., cabc.Awaitable[object]]:
    """Return a service stub that commits once, then cancels the request."""
    has_cancelled = False

    async def wrapper(*args: object, **kwargs: object) -> object:
        """Delegate to the real service, then cancel the first attempt."""
        nonlocal has_cancelled
        result = await real(*args, **kwargs)
        if not has_cancelled:
            has_cancelled = True
            raise asyncio.CancelledError
        return result

    return wrapper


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


@dataclasses.dataclass(frozen=True, slots=True)
class _UploadReleaseCase:
    """One upload release scenario exercised through the HTTP boundary."""

    error_type: type[BaseException]
    expected_status: int | None
    reason: str
    key: str
    logger_name: str


async def _post_upload_release_case(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: _UploadReleaseCase,
) -> tuple[httpx.Response | None, httpx.Response, _RecordingMetrics, list[str]]:
    """Patch the upload service to fail once, then send and retry the request."""
    metrics = _RecordingMetrics()
    monkeypatch.setattr(
        source_intake_resources,
        "register_upload",
        _fail_first_service("register_upload", case.error_type),
    )
    request = TextUploadRequest(key=case.key, payload=b"hello\n")
    monkeypatch.setattr(
        source_idempotency_module,
        "logger",
        get_logger(case.logger_name),
    )

    with collect_log_records(case.logger_name) as records:
        async with source_intake_client(
            session_factory, tmp_path, metrics=metrics
        ) as client:
            if issubclass(case.error_type, Exception):
                first = await post_text_upload(client, request)
            else:
                with pytest.raises(case.error_type):
                    await post_text_upload(client, request)
                first = None
            retry = await post_text_upload(client, request)

    messages = wait_for_message(
        records,
        "source_intake_idempotency_claim_released",
        timeout_seconds=5.0,
    )
    return first, retry, metrics, messages


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        _UploadReleaseCase(
            error_type=asyncio.CancelledError,
            expected_status=None,
            reason="cancelled",
            key="cancel-upload-key",
            logger_name="episodic.api.source_idempotency.cancellation_test",
        ),
        _UploadReleaseCase(
            error_type=RuntimeError,
            expected_status=500,
            reason="failed",
            key="failed-upload-key",
            logger_name="episodic.api.source_idempotency.failed_test",
        ),
    ],
    ids=["cancelled", "failed"],
)
async def test_upload_release_paths_retry_after_failure(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: _UploadReleaseCase,
) -> None:
    """Cancelled and failed uploads release the claim, log it, and can retry."""
    first, retry, metrics, messages = await _post_upload_release_case(
        session_factory, tmp_path, monkeypatch, case
    )

    if case.expected_status is not None:
        assert first is not None, "the failed attempt must return a response"
        assert first.status_code == case.expected_status, first.text
    assert retry.status_code == 201, retry.text
    assert (
        _RELEASE_COUNTER,
        {"operation": "upload.create", "reason": case.reason},
    ) in metrics.counters, metrics.counters
    assert messages, messages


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


@pytest.mark.asyncio
async def test_cancellation_after_commit_is_at_least_once(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation after the write commits can duplicate the resource."""
    real_create = typ.cast(
        "cabc.Callable[..., cabc.Awaitable[object]]",
        source_intake_resources.create_ingestion_job,
    )
    monkeypatch.setattr(
        source_intake_resources,
        "create_ingestion_job",
        _commit_then_cancel(real_create),
    )

    async with source_intake_client(session_factory, tmp_path) as client:
        profile_id = await create_series_profile(client)
        body = {"series_profile_id": profile_id, "target_episode_id": None}
        headers = {"Idempotency-Key": "after-commit-key"}
        with pytest.raises(asyncio.CancelledError):
            await client.post("/v1/ingestion-jobs", headers=headers, json=body)
        retry = await client.post("/v1/ingestion-jobs", headers=headers, json=body)
        listing = await client.get("/v1/ingestion-jobs")

    assert retry.status_code == 201, retry.text
    assert listing.status_code == 200, listing.text
    assert listing.json()["total"] == 2, listing.text

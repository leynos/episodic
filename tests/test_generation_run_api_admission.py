"""Generation-run API admission failure integration tests."""

import dataclasses as dc
import datetime as dt
import typing as typ
import uuid

import httpx
import pytest

from episodic.api import create_app
from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.generation_claim import ExecutionClaim
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.generation import GenerationRunAdmissionError
from episodic.observability import RecordingTracer
from tests.fixtures.api import build_api_dependencies
from tests.fixtures.generation_run_api import (
    HeaderPrincipalAuthorization,
    RecordingLauncher,
    create_ready_ingestion_job,
    generation_payload,
)

if typ.TYPE_CHECKING:
    from httpx._transports.asgi import _ASGIApp
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from syrupy.assertion import SnapshotAssertion

    from episodic.canonical.domain import GenerationRun


async def _post_generation_run(
    client: httpx.AsyncClient,
    job_id: str,
) -> httpx.Response:
    """Submit one authenticated generation request for a ready job."""
    return await client.post(
        f"/v1/ingestion-jobs/{job_id}/generation-runs",
        headers={
            "Authorization": "Bearer principal-a",
            "Idempotency-Key": "admission-key",
        },
        json=generation_payload(),
    )


_NOW = dt.datetime(2026, 8, 6, 11, 0, tzinfo=dt.UTC)


class _ClaimingLauncher:
    """Claim the run for execution, then reject its launch."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        """Store the session factory used for the competing claim."""
        self._session_factory = session_factory

    async def launch(self, run_id: uuid.UUID) -> None:
        """Claim the run before raising an admission failure."""
        async with SqlAlchemyUnitOfWork(self._session_factory) as uow:
            await uow.generation_runs.claim_run_for_execution(
                run_id,
                ExecutionClaim(
                    current_node="draft",
                    started_at=_NOW,
                    lease_expires_at=None,
                ),
            )
            await uow.commit()
        msg = "capacity exhausted"
        raise GenerationRunAdmissionError(msg)


@pytest.mark.asyncio
async def test_launch_failure_does_not_overwrite_a_claimed_run(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A capacity rejection after a claim leaves the running run untouched."""
    launcher = _ClaimingLauncher(session_factory)
    dependencies = dc.replace(
        build_api_dependencies(session_factory),
        authorization=HeaderPrincipalAuthorization(),
        launcher=typ.cast("typ.Any", launcher),
    )
    transport = httpx.ASGITransport(app=typ.cast("_ASGIApp", create_app(dependencies)))
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        headers = {"Authorization": "Bearer principal-a"}
        job_id = await create_ready_ingestion_job(client, headers)
        response = await _post_generation_run(client, job_id)

    assert response.status_code == 503, response.text
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        job = await uow.ingestion_jobs.get(uuid.UUID(job_id))
        assert job is not None, f"missing job {job_id}"
        assert job.target_episode_id is not None, job
        runs = await uow.generation_runs.list_runs(job.target_episode_id)
    assert len(runs) == 1, runs
    assert runs[0].status is GenerationRunStatus.RUNNING, runs[0]
    assert runs[0].error_category is None, runs[0]


@dc.dataclass(frozen=True, slots=True)
class _FailureCase:
    """One launcher failure and its expected persisted classification."""

    category: str
    failure: Exception
    expected_status: int
    expected_code: str | None


_FAILURE_CASES = (
    pytest.param(
        _FailureCase(
            "launcher.overloaded",
            GenerationRunAdmissionError("capacity exhausted"),
            503,
            "generation_overloaded",
        ),
        id="overloaded",
    ),
    pytest.param(
        _FailureCase(
            "launcher.scheduling",
            RuntimeError("task allocation failed"),
            500,
            None,
        ),
        id="scheduling",
    ),
)


async def _post_with_launcher_failure(
    session_factory: async_sessionmaker[AsyncSession],
    tracer: RecordingTracer,
    failure: Exception,
) -> tuple[httpx.Response, list[GenerationRun]]:
    """Post one run with a failing launcher and return the stored runs."""
    launcher = RecordingLauncher()
    launcher.launch.side_effect = failure
    dependencies = dc.replace(
        build_api_dependencies(session_factory),
        authorization=HeaderPrincipalAuthorization(),
        launcher=launcher,
        tracer=tracer,
    )
    transport = httpx.ASGITransport(app=typ.cast("_ASGIApp", create_app(dependencies)))
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        headers = {"Authorization": "Bearer principal-a"}
        job_id = await create_ready_ingestion_job(client, headers)
        response = await _post_generation_run(client, job_id)
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        job = await uow.ingestion_jobs.get(uuid.UUID(job_id))
        assert job is not None, f"missing job {job_id}"
        assert job.target_episode_id is not None, job
        runs = await uow.generation_runs.list_runs(job.target_episode_id)
    return response, list(runs)


@pytest.mark.parametrize("case", _FAILURE_CASES)
@pytest.mark.asyncio
async def test_generation_run_launch_failure_marks_persisted_run_failed(
    session_factory: async_sessionmaker[AsyncSession],
    snapshot: SnapshotAssertion,
    case: _FailureCase,
) -> None:
    """A launcher failure records one terminal run with its bounded category."""
    tracer = RecordingTracer()
    response, runs = await _post_with_launcher_failure(
        session_factory,
        tracer,
        case.failure,
    )

    assert response.status_code == case.expected_status, response.text
    if case.expected_code is not None:
        assert response.json()["code"] == case.expected_code, response.text
    assert len(runs) == 1, runs
    assert runs[0].status is GenerationRunStatus.FAILED, runs[0]
    assert runs[0].error_category == case.category, runs[0]
    command_span = next(
        span for span in tracer.spans if span.name == "generation_run.command"
    )
    assert command_span.attributes["run_id"] == str(runs[0].id), command_span
    assert {
        key: value for key, value in command_span.attributes.items() if key != "run_id"
    } == snapshot, command_span
    assert command_span.is_completed, command_span


@pytest.mark.asyncio
async def test_generation_run_rejects_requests_without_a_launcher(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An unavailable launcher rejects creation before materialisation begins."""
    dependencies = dc.replace(
        build_api_dependencies(session_factory),
        authorization=HeaderPrincipalAuthorization(),
        launcher=None,
    )
    transport = httpx.ASGITransport(app=typ.cast("_ASGIApp", create_app(dependencies)))
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        headers = {"Authorization": "Bearer principal-a"}
        job_id = await create_ready_ingestion_job(client, headers)
        response = await _post_generation_run(client, job_id)

    assert response.status_code == 503, response.text
    assert response.json()["code"] == "service_unavailable", response.text
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        job = await uow.ingestion_jobs.get(uuid.UUID(job_id))
    assert job is not None, f"missing job {job_id}"
    assert job.target_episode_id is None, job

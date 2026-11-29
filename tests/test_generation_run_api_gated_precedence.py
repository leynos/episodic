"""Keyed QA-gated conflict and in-flight precedence (D22, INV-12).

A reused key must not turn a malformed body into a ``409``. The in-work path
validates through the conflict precondition, so a malformed budget or a gated
rationale still reports its ``400``; an in-flight duplicate with a valid body
reports its ``409`` after that validation.
"""

import datetime as dt
import typing as typ

import pytest

from episodic.api.source_intake_support import json_body_hash
from episodic.canonical.idempotency import IdempotencyAcquireRequest
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from tests.fixtures.generation_run_api import create_ready_ingestion_job
from tests.test_generation_run_api import _assert_error_envelope, _ExpectedError
from tests.test_generation_run_api_quality_modes import (
    _ACCEPTING_MODES,
    _GATED_ENDPOINT,
    _HEADERS,
    _client,
    _dependencies,
    _gated_payload,
)

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (
            {"budget_hints": ["not", "an", "object"]},
            _ExpectedError(
                status=400,
                code="validation_error",
                message="budget_hints must be a JSON object.",
                details={"field": "budget_hints", "constraint": "object"},
            ),
        ),
        (
            {"skip_qa_rationale": "Not allowed here."},
            _ExpectedError(
                status=400,
                code="validation_error",
                message=(
                    "skip_qa_rationale is not accepted with quality_mode qa_gated."
                ),
                details={
                    "field": "skip_qa_rationale",
                    "constraint": "exclusive_with_quality_mode",
                    "quality_mode": "qa_gated",
                },
            ),
        ),
    ],
    ids=["malformed-budget", "gated-rationale"],
)
async def test_a_keyed_gated_conflict_reports_the_body_error_first(
    session_factory: async_sessionmaker[AsyncSession],
    change: dict[str, object],
    expected: _ExpectedError,
) -> None:
    """A reused gated key does not turn a malformed body into a 409 (D22)."""
    headers = {**_HEADERS, "Idempotency-Key": "gated-conflict-precedence"}
    async with _client(_dependencies(session_factory, _ACCEPTING_MODES)) as client:
        job = await create_ready_ingestion_job(client, _HEADERS)
        endpoint = _GATED_ENDPOINT.format(job=job)
        first = await client.post(endpoint, headers=headers, json=_gated_payload())
        second = await client.post(
            endpoint,
            headers=headers,
            json={**_gated_payload(), **change},
        )

    assert first.status_code == 202, first.text
    _assert_error_envelope(second, expected)


@pytest.mark.asyncio
async def test_a_keyed_gated_in_flight_request_reports_its_409(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An in-flight gated request validates, then reports the 409."""
    key = "gated-in-flight"
    payload = _gated_payload()
    await _seed_in_flight(session_factory, key, payload)
    async with _client(_dependencies(session_factory, _ACCEPTING_MODES)) as client:
        job = await create_ready_ingestion_job(client, _HEADERS)
        response = await client.post(
            _GATED_ENDPOINT.format(job=job),
            headers={**_HEADERS, "Idempotency-Key": key},
            json=payload,
        )

    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == "idempotency_in_progress", body
    assert "record_id" in body["details"], body


async def _seed_in_flight(
    session_factory: async_sessionmaker[AsyncSession],
    key: str,
    payload: dict[str, object],
) -> None:
    """Create the in-flight idempotency record a duplicate request finds."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.idempotency.acquire(
            request=IdempotencyAcquireRequest(
                principal_id="principal-a",
                operation="generation_run.create",
                idempotency_key=key,
                body_hash=json_body_hash(payload),
                expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1),
            )
        )
        await uow.commit()

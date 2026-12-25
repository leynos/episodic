"""REST scenarios for source-attachment replay and concurrency.

These post to ``/v1/ingestion-jobs/{id}/sources`` through the helpers in
``tests.test_source_intake_api_contract_support``, on the py-pglite
``session_factory`` (skipped under ``EPISODIC_TEST_DB=sqlite``). They check that
a key replays only for the job it was first used on, that claims written before
the job was bound to the key conflict rather than replay, and that concurrent
attachments all persist while only one advances the job to
``ready_for_generation``.
"""

import asyncio
import typing as typ
from unittest import mock

import pytest
import sqlalchemy as sa

from episodic.api.source_intake_support import json_body_hash
from episodic.canonical.idempotency import IdempotencyState
from episodic.canonical.storage.ingestion_job_repositories import (
    SqlAlchemyIngestionJobRepository,
)
from episodic.canonical.storage.source_intake_models import IdempotencyRecordModel
from tests.fixtures.recording_metrics import RecordingMetrics
from tests.fixtures.source_intake_api import source_intake_client
from tests.test_source_intake_api_contract_support import (
    _create_ingestion_job,
    _create_series_profile,
    _post_attach_source,
    _source_intake_client,
    _source_uri_payload,
)

if typ.TYPE_CHECKING:
    import uuid
    from pathlib import Path

    import httpx
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.domain import IntakeState


async def _list_source_ids(client: httpx.AsyncClient, job_id: str) -> list[str]:
    """Return the identifiers of the sources attached to a job."""
    response = await client.get(f"/v1/ingestion-jobs/{job_id}/sources")
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["items"]]


@pytest.mark.asyncio
async def test_source_attachment_replays_only_for_the_same_job(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """A key replays for its own job and conflicts when reused for another."""
    metrics = RecordingMetrics()
    async with source_intake_client(
        session_factory, tmp_path, metrics=metrics
    ) as client:
        profile_id = await _create_series_profile(client)
        first_job = await _create_ingestion_job(client, profile_id)
        second_job = await _create_ingestion_job(client, profile_id)
        created, replay, other_job = [
            await _post_attach_source(
                client,
                job_id,
                idempotency_key="attachment-replay",
                payload=_source_uri_payload(),
            )
            for job_id in (first_job, first_job, second_job)
        ]
        first_sources = await _list_source_ids(client, first_job)
        second_sources = await _list_source_ids(client, second_job)

    assert created.status_code == 201, created.text
    assert replay.status_code == 201, replay.text
    assert replay.json() == created.json(), replay.text
    assert other_job.status_code == 409, other_job.text
    assert other_job.json()["code"] == "idempotency_conflict", other_job.text
    assert first_sources == [created.json()["id"]], first_sources
    assert second_sources == [], second_sources
    assert [
        labels["outcome"]
        for name, labels in metrics.counters
        if name == "source_intake_idempotency_outcomes_total"
        and labels["operation"] == "ingestion_job.source.attach"
    ] == ["acquired", "replay", "conflict"], metrics.counters


@pytest.mark.parametrize(
    "state", [IdempotencyState.COMPLETED, IdempotencyState.IN_FLIGHT]
)
@pytest.mark.asyncio
async def test_a_claim_from_before_job_binding_never_replays(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    state: IdempotencyState,
) -> None:
    """An old claim cannot prove its job, so every retry conflicts safely."""
    payload = _source_uri_payload()
    async with _source_intake_client(session_factory, tmp_path) as client:
        profile_id = await _create_series_profile(client)
        jobs = [await _create_ingestion_job(client, profile_id) for _ in range(2)]
        created = await _post_attach_source(
            client, jobs[0], idempotency_key="before-upgrade", payload=payload
        )
        async with session_factory() as session, session.begin():
            await session.execute(
                sa
                .update(IdempotencyRecordModel)
                .where(IdempotencyRecordModel.idempotency_key == "before-upgrade")
                .values(
                    body_hash=json_body_hash(payload),
                    state=state,
                    serialised_outcome=(
                        IdempotencyRecordModel.serialised_outcome
                        if state is IdempotencyState.COMPLETED
                        else None
                    ),
                )
            )
        retries = [
            await _post_attach_source(
                client, job_id, idempotency_key="before-upgrade", payload=payload
            )
            for job_id in jobs
        ]
        sources = [await _list_source_ids(client, job_id) for job_id in jobs]

    assert created.status_code == 201, created.text
    assert [retry.status_code for retry in retries] == [409, 409], retries
    assert {retry.json()["code"] for retry in retries} == {"idempotency_conflict"}, (
        "an old claim must not replay or report progress"
    )
    assert sources == [[created.json()["id"]], []], "a retry must attach nothing"


@pytest.mark.asyncio
async def test_concurrent_source_attachments_transition_the_job_once(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """Concurrent attachments all persist, but only one readies the job."""
    transition = SqlAlchemyIngestionJobRepository.transition_intake_state
    transitions: list[bool] = []

    async def record_transition(
        self: SqlAlchemyIngestionJobRepository,
        job_id: uuid.UUID,
        *,
        from_state: IntakeState,
        to_state: IntakeState,
    ) -> bool:
        """Run the real conditional update and record whether it matched."""
        changed = await transition(
            self, job_id, from_state=from_state, to_state=to_state
        )
        transitions.append(changed)
        return changed

    transition_spy = mock.patch.object(
        SqlAlchemyIngestionJobRepository,
        "transition_intake_state",
        autospec=True,
        side_effect=record_transition,
    )
    with transition_spy:
        async with _source_intake_client(session_factory, tmp_path) as client:
            job_id = await _create_ingestion_job(
                client, await _create_series_profile(client)
            )
            responses = await asyncio.gather(
                *(
                    _post_attach_source(
                        client,
                        job_id,
                        idempotency_key=f"concurrent-source-{index}",
                        payload=_source_uri_payload(),
                    )
                    for index in range(3)
                )
            )
            source_ids = await _list_source_ids(client, job_id)
            polled = await client.get(f"/v1/ingestion-jobs/{job_id}")

    assert [response.status_code for response in responses] == [201] * 3, responses
    assert sorted(source_ids) == sorted(
        response.json()["id"] for response in responses
    ), source_ids
    assert sorted(transitions) == [False, False, True], transitions
    assert polled.json()["intake_state"] == "ready_for_generation", polled.text

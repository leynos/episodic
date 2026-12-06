"""Idempotency and durable-reuse tests for episode generation-run creation.

Coverage spans HTTP replay, durable key scope, accepted-input comparison
(including JSONB normalization), source pinning, launcher availability, and the
creation span's outcomes.
"""

import datetime as dt
import typing as typ
import uuid

import pytest
import sqlalchemy as sa

from episodic.api.resources.generation_runs_create_support import (
    _parse_create_request,
    _validate_quality_request,
    episode_create_body_hash,
)
from episodic.canonical.generation_quality import QualityMode
from episodic.canonical.idempotency import IdempotencyAcquireRequest
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.generation_run_models import GenerationRunRecord
from episodic.generation.run_creation import durable_idempotency_key
from episodic.observability import RecordingTracer
from tests.canonical_storage._generation_run_support import count_records
from tests.fixtures.episode_regeneration import (
    RegenerableEpisodeOptions,
    seed_regenerable_episode,
)
from tests.fixtures.episode_regeneration_api import (
    OPERATION,
    PRINCIPAL_A,
    PRINCIPAL_B,
    RegenerationInstrumentation,
    episode_payload,
    post_episode_run,
    regeneration_client,
    run_records,
)
from tests.fixtures.generation_run_api import (
    RecordingLauncher,
    create_ready_ingestion_job,
)

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

NOW = dt.datetime(2026, 8, 2, 9, 0, tzinfo=dt.UTC)


@pytest.mark.asyncio
async def test_fresh_regeneration_creates_one_run_on_the_existing_episode(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A fresh key creates a pending run that reuses the pinned source."""
    seeded = await seed_regenerable_episode(session_factory)
    launcher = RecordingLauncher()
    async with regeneration_client(session_factory, launcher=launcher) as client:
        response = await post_episode_run(client, seeded.episode_id)

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["episode_id"] == str(seeded.episode_id), body
    assert body["source_bundle_id"] == str(seeded.source_bundle_id), body
    assert body["status"] == "pending", body
    assert response.headers["Location"] == f"/v1/generation-runs/{body['id']}", (
        "unexpected value"
    )
    assert response.headers["Retry-After"] == "1", response.headers["Retry-After"]
    assert launcher.run_ids == [uuid.UUID(body["id"])], launcher.run_ids
    stored = await count_records(session_factory, GenerationRunRecord)
    assert stored == 2, "the seeded predecessor plus one regeneration run"


@pytest.mark.asyncio
async def test_same_key_and_body_replays_without_another_launch(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An identical retry returns the stored response and starts no work."""
    seeded = await seed_regenerable_episode(session_factory)
    launcher = RecordingLauncher()
    async with regeneration_client(session_factory, launcher=launcher) as client:
        first = await post_episode_run(client, seeded.episode_id)
        replay = await post_episode_run(client, seeded.episode_id)

    assert first.status_code == replay.status_code == 202, first.status_code
    assert replay.json() == first.json(), replay.json()
    assert replay.headers["Location"] == first.headers["Location"], "unexpected value"
    assert len(launcher.run_ids) == 1, len(launcher.run_ids)
    assert await count_records(session_factory, GenerationRunRecord) == 2, (
        "unexpected value"
    )


@pytest.mark.asyncio
async def test_changed_body_or_target_under_the_same_key_conflicts(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The HTTP fingerprint covers the target episode and every accepted field."""
    first_episode = await seed_regenerable_episode(session_factory)
    second_episode = await seed_regenerable_episode(session_factory)
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        accepted = await post_episode_run(client, first_episode.episode_id)
        changed_body = await post_episode_run(
            client,
            first_episode.episode_id,
            payload=episode_payload(skip_qa_rationale="Changed."),
        )
        changed_target = await post_episode_run(client, second_episode.episode_id)

    assert accepted.status_code == 202, accepted.text
    for conflict in (changed_body, changed_target):
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["code"] == "idempotency_conflict", "unexpected value"


@pytest.mark.asyncio
async def test_distinct_keys_and_principals_get_their_own_runs(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A new key is a new run; another principal owns a separate key scope."""
    first = await seed_regenerable_episode(session_factory)
    second = await seed_regenerable_episode(
        session_factory,
        RegenerableEpisodeOptions(actor="principal-b"),
    )
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        first_key = await post_episode_run(client, first.episode_id, key="shared")
        second_key = await post_episode_run(client, first.episode_id, key="another")
        async with regeneration_client(
            session_factory,
            launcher=RecordingLauncher(),
            headers=PRINCIPAL_B,
        ) as other_client:
            other_principal = await post_episode_run(
                other_client,
                second.episode_id,
                key="shared",
            )

    assert first_key.status_code == second_key.status_code == 202, first_key.status_code
    assert other_principal.status_code == 202, other_principal.text
    assert len({first_key.json()["id"], second_key.json()["id"]}) == 2, (
        "unexpected value"
    )
    assert other_principal.json()["actor"] == "principal-b", "unexpected value"
    assert other_principal.json()["id"] != first_key.json()["id"], "unexpected value"


@pytest.mark.asyncio
async def test_replay_does_not_require_a_configured_launcher(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A stored response replays even when no launcher is configured."""
    seeded = await seed_regenerable_episode(session_factory)
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        accepted = await post_episode_run(client, seeded.episode_id)
    async with regeneration_client(session_factory, launcher=None) as client:
        replay = await post_episode_run(client, seeded.episode_id)
        fresh = await post_episode_run(client, seeded.episode_id, key="other-key")

    assert accepted.status_code == replay.status_code == 202, accepted.status_code
    assert replay.json() == accepted.json(), replay.json()
    assert fresh.status_code == 503, fresh.text
    assert fresh.json()["code"] == "service_unavailable", fresh.json()["code"]
    # Fresh work is refused before persistence: only the seeded predecessor
    # and the accepted run exist, so no launcher-less orphan is left behind.
    runs = await count_records(session_factory, GenerationRunRecord)
    assert runs == 2, runs


@pytest.mark.asyncio
async def test_in_flight_request_is_reported_without_creating_a_run(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An identical request still in flight is a 409, not a second run."""
    seeded = await seed_regenerable_episode(session_factory)
    payload = episode_payload()
    request = _parse_create_request(payload)
    request = _validate_quality_request(
        request,
        payload,
        frozenset({QualityMode.DRAFT_WITHOUT_QA}),
    )
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.idempotency.acquire(
            request=IdempotencyAcquireRequest(
                principal_id="principal-a",
                operation=OPERATION,
                idempotency_key="episode-key",
                body_hash=episode_create_body_hash(seeded.episode_id, request),
                expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1),
            )
        )
        await uow.commit()
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        response = await post_episode_run(client, seeded.episode_id)

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "idempotency_in_progress", response.json()["code"]
    assert await count_records(session_factory, GenerationRunRecord) == 1, (
        "unexpected value"
    )


@pytest.mark.asyncio
async def test_episode_first_collision_rejects_ingestion_key_reuse(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An ingestion key equal to a derived durable key finds the other scope."""
    seeded = await seed_regenerable_episode(session_factory)
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        job = await create_ready_ingestion_job(client, PRINCIPAL_A, key_prefix="first")
        episode_run = await post_episode_run(client, seeded.episode_id, key="forward")
        collided_key = durable_idempotency_key(seeded.episode_id, "forward")
        ingestion = await client.post(
            f"/v1/ingestion-jobs/{job}/generation-runs",
            headers={**PRINCIPAL_A, "Idempotency-Key": collided_key},
            json=episode_payload(),
        )

    assert episode_run.status_code == 202, episode_run.text
    assert ingestion.status_code == 409, ingestion.text
    assert ingestion.json()["code"] == "generation_run_scope_conflict", ingestion.text


@pytest.mark.asyncio
async def test_ingestion_first_collision_rejects_episode_key_reuse(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An episode key equal to an ingestion key finds the other scope's run."""
    seeded = await seed_regenerable_episode(session_factory)
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        job = await create_ready_ingestion_job(client, PRINCIPAL_A, key_prefix="second")
        durable_key = durable_idempotency_key(seeded.episode_id, "reverse")
        ingestion = await client.post(
            f"/v1/ingestion-jobs/{job}/generation-runs",
            headers={**PRINCIPAL_A, "Idempotency-Key": durable_key},
            json=episode_payload(),
        )
        episode_run = await post_episode_run(client, seeded.episode_id, key="reverse")

    assert ingestion.status_code == 202, ingestion.text
    assert episode_run.status_code == 409, episode_run.text
    assert episode_run.json()["code"] == "generation_run_request_conflict", (
        episode_run.text
    )


@pytest.mark.asyncio
async def test_stored_run_carries_the_server_scope_marker(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The marker is durable, target-bound, and absent from the response."""
    seeded = await seed_regenerable_episode(session_factory)
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        response = await post_episode_run(client, seeded.episode_id)
        stored = await _stored_configuration(session_factory)

    assert response.status_code == 202, response.text
    marker = typ.cast("dict[str, object]", stored["_episodic_generation_scope"])
    assert marker["creation"] == "episode_regeneration", marker
    assert marker["episode_id"] == str(seeded.episode_id), marker
    fingerprint = marker.get("fingerprint")
    assert isinstance(fingerprint, str), marker
    assert len(fingerprint) == 64, marker
    assert "_episodic_generation_scope" not in response.json()["configuration"], (
        response.text
    )


async def _stored_configuration(
    session_factory: async_sessionmaker[AsyncSession],
) -> dict[str, object]:
    """Return the configuration of the most recent persisted run."""
    records = await run_records(session_factory)
    return records[-1].configuration


@pytest.mark.asyncio
async def test_episode_create_span_records_acceptance_and_rejection(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The creation span records accepted and rejected outcomes."""
    seeded = await seed_regenerable_episode(session_factory)
    tracer = RecordingTracer()
    async with regeneration_client(
        session_factory,
        launcher=RecordingLauncher(),
        instrumentation=RegenerationInstrumentation(tracer=tracer),
    ) as client:
        accepted = await post_episode_run(client, seeded.episode_id)
        rejected = await post_episode_run(
            client,
            seeded.episode_id,
            payload=episode_payload(unknown_field="value"),
        )

    assert accepted.status_code == 202, accepted.text
    assert rejected.status_code == 400, rejected.text
    spans = [
        span for span in tracer.spans if span.name == "generation_run.episode_command"
    ]
    assert len(spans) == 2, spans
    assert spans[0].attributes["operation"] == OPERATION, spans[0].attributes
    assert spans[0].attributes["outcome"] == "accepted", spans[0].attributes
    assert spans[0].attributes["run_id"] == accepted.json()["id"], spans[0].attributes
    assert spans[1].attributes["outcome"] == "rejected", spans[1].attributes
    assert spans[1].attributes["failure_category"] == "invalid_input", spans[
        1
    ].attributes


async def _remove_episode_ownership(
    session_factory: async_sessionmaker[AsyncSession],
    episode_id: uuid.UUID,
) -> None:
    """Reassign the episode's runs so the original principal owns none."""
    async with session_factory() as session:
        await session.execute(
            sa
            .update(GenerationRunRecord)
            .where(GenerationRunRecord.episode_id == episode_id)
            .values(actor="principal-b")
        )
        await session.commit()


@pytest.mark.asyncio
async def test_stored_replay_requires_current_episode_access(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A stored response cannot replay after the actor loses ownership."""
    seeded = await seed_regenerable_episode(session_factory)
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        accepted = await post_episode_run(client, seeded.episode_id)
    assert accepted.status_code == 202, accepted.text
    await _remove_episode_ownership(session_factory, seeded.episode_id)

    async with regeneration_client(session_factory, launcher=None) as client:
        replay = await post_episode_run(client, seeded.episode_id)

    assert replay.status_code == 404, replay.text


@pytest.mark.asyncio
async def test_inaccessible_target_reports_404_before_a_key_conflict(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Authorization outranks a reused-key body conflict."""
    seeded = await seed_regenerable_episode(session_factory)
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        accepted = await post_episode_run(client, seeded.episode_id)
    assert accepted.status_code == 202, accepted.text
    await _remove_episode_ownership(session_factory, seeded.episode_id)

    async with regeneration_client(session_factory, launcher=None) as client:
        response = await post_episode_run(
            client,
            seeded.episode_id,
            payload=episode_payload(skip_qa_rationale="Different meaning."),
        )

    assert response.status_code == 404, response.text

"""Validation, eligibility, and scheduling tests for episode regeneration."""

import typing as typ

import pytest

from episodic.canonical.domain import GenerationRunStatus, IntakeState
from episodic.canonical.storage.generation_run_models import GenerationRunRecord
from episodic.canonical.storage.source_intake_models import IdempotencyRecordModel
from episodic.generation.launcher import GenerationRunAdmissionError
from tests.canonical_storage._generation_run_support import count_records
from tests.fixtures.episode_regeneration import (
    RegenerableEpisodeOptions,
    seed_regenerable_episode,
)
from tests.fixtures.episode_regeneration_api import (
    PRINCIPAL_B,
    episode_payload,
    post_episode_run,
    regeneration_client,
    run_records,
)
from tests.fixtures.generation_run_api import RecordingLauncher

if typ.TYPE_CHECKING:
    import httpx
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


async def _post_rejected(
    session_factory: async_sessionmaker[AsyncSession],
    payload: dict[str, object],
) -> httpx.Response:
    """Post an invalid creation body for a freshly seeded episode."""
    seeded = await seed_regenerable_episode(session_factory)
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        return await post_episode_run(client, seeded.episode_id, payload=payload)


def _rejecting_launcher(error: Exception) -> RecordingLauncher:
    """Return a launcher whose every admission raises ``error``."""
    launcher = RecordingLauncher()
    launcher.launch.side_effect = error
    return launcher


@pytest.mark.parametrize("key", [None, "   "])
@pytest.mark.asyncio
async def test_missing_or_blank_key_is_rejected_before_creation(
    session_factory: async_sessionmaker[AsyncSession],
    key: str | None,
) -> None:
    """The header is required and non-blank, with no run side effect."""
    seeded = await seed_regenerable_episode(session_factory)
    launcher = RecordingLauncher()
    async with regeneration_client(session_factory, launcher=launcher) as client:
        response = await post_episode_run(client, seeded.episode_id, key=key)

    assert response.status_code == 400, response.text
    assert response.json()["details"] == {
        "field": "Idempotency-Key",
        "constraint": "required",
    }, response.text
    assert not launcher.run_ids, launcher.run_ids
    runs = await count_records(session_factory, GenerationRunRecord)
    assert runs == 1, runs


@pytest.mark.parametrize(
    "extra",
    [
        {"actor": "spoofed@example.test"},
        {"episode_id": "018f0c2a-0000-7000-8000-000000000002"},
        {"source_bundle_id": "018f0c2a-0000-7000-8000-000000000003"},
        {"_episodic_generation_scope": {"creation": "episode_regeneration"}},
    ],
)
@pytest.mark.asyncio
async def test_unknown_fields_are_rejected(
    session_factory: async_sessionmaker[AsyncSession],
    extra: dict[str, object],
) -> None:
    """Actor, source selection, and internal metadata cannot arrive by body."""
    response = await _post_rejected(
        session_factory,
        episode_payload(**extra),
    )

    assert response.status_code == 400, response.text
    assert response.json()["details"]["field"] == next(iter(extra)), response.text


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("template_id", "not-a-uuid"),
        ("prompt_overrides", ["tone"]),
        ("budget_hints", ["tokens"]),
    ],
)
@pytest.mark.asyncio
async def test_configuration_values_are_type_checked(
    session_factory: async_sessionmaker[AsyncSession],
    field_name: str,
    value: object,
) -> None:
    """Configuration fields keep their documented JSON types."""
    response = await _post_rejected(
        session_factory,
        episode_payload(**{field_name: value}),
    )

    assert response.status_code == 400, response.text
    assert response.json()["details"]["field"] == field_name, response.text


@pytest.mark.asyncio
async def test_oversized_body_is_rejected_before_any_side_effect(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A body above 16 KiB creates no idempotency record and no run."""
    seeded = await seed_regenerable_episode(session_factory)
    launcher = RecordingLauncher()
    async with regeneration_client(session_factory, launcher=launcher) as client:
        response = await post_episode_run(
            client,
            seeded.episode_id,
            payload=episode_payload(prompt_overrides={"notes": "x" * 17_000}),
        )

    assert response.status_code == 413, response.text
    assert response.json()["code"] == "payload_too_large", response.text
    assert not launcher.run_ids, launcher.run_ids
    runs = await count_records(session_factory, GenerationRunRecord)
    records = await count_records(session_factory, IdempotencyRecordModel)
    assert runs == 1, runs
    assert records == 0, records


@pytest.mark.asyncio
async def test_maximum_size_body_fits_the_stored_response_budget(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A canonical body just under 16 KiB still produces a storable response."""
    seeded = await seed_regenerable_episode(session_factory)
    payload = episode_payload(prompt_overrides={"notes": "x" * 15_500})
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        response = await post_episode_run(client, seeded.episode_id, payload=payload)

    assert response.status_code == 202, response.text
    notes = response.json()["configuration"]["prompt_overrides"]["notes"]
    assert len(notes) == 15_500, len(notes)


@pytest.mark.asyncio
async def test_episode_without_a_successful_predecessor_is_a_prerequisite(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An owned episode whose only run is pending reports 409, not 404."""
    seeded = await seed_regenerable_episode(
        session_factory,
        RegenerableEpisodeOptions(predecessor_status=GenerationRunStatus.PENDING),
    )
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        response = await post_episode_run(client, seeded.episode_id)

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "generation_prerequisite", response.text


@pytest.mark.parametrize(
    "options",
    [
        RegenerableEpisodeOptions(job_owner="principal-b"),
        RegenerableEpisodeOptions(intake_state=IntakeState.AWAITING_SOURCES),
        RegenerableEpisodeOptions(target_is_episode=False),
    ],
)
@pytest.mark.asyncio
async def test_mismatched_source_association_is_a_prerequisite(
    session_factory: async_sessionmaker[AsyncSession],
    options: RegenerableEpisodeOptions,
) -> None:
    """A job that is not owned, ready, and targeted cannot supply the source."""
    seeded = await seed_regenerable_episode(session_factory, options)
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        response = await post_episode_run(client, seeded.episode_id)

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "generation_prerequisite", response.text


@pytest.mark.asyncio
async def test_foreign_episode_is_concealed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Another principal's episode is reported as absent."""
    seeded = await seed_regenerable_episode(session_factory)
    async with regeneration_client(
        session_factory,
        launcher=RecordingLauncher(),
        headers=PRINCIPAL_B,
    ) as client:
        foreign = await post_episode_run(client, seeded.episode_id)

    assert foreign.status_code == 404, foreign.text
    assert foreign.json()["code"] == "episode_generation_runs_not_found", foreign.text


@pytest.mark.asyncio
async def test_launcher_failures_are_classified_and_recorded(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Admission rejects with 503; a generic scheduling fault is a 500."""
    seeded = await seed_regenerable_episode(session_factory)
    async with regeneration_client(
        session_factory,
        launcher=_rejecting_launcher(GenerationRunAdmissionError("capacity")),
    ) as client:
        overloaded = await post_episode_run(client, seeded.episode_id)
    async with regeneration_client(
        session_factory,
        launcher=_rejecting_launcher(RuntimeError("scheduler unavailable")),
    ) as client:
        failed = await post_episode_run(client, seeded.episode_id, key="second-key")

    assert overloaded.status_code == 503, overloaded.text
    assert overloaded.json()["code"] == "generation_overloaded", overloaded.text
    assert failed.status_code == 500, failed.text
    categories = {
        record.error_category
        for record in await run_records(session_factory)
        if record.error_category is not None
    }
    assert categories == {"launcher.overloaded", "launcher.scheduling"}, categories

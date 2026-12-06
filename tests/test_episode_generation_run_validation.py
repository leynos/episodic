"""Validation, eligibility, and scheduling tests for episode regeneration.

The tests cover request parsing, the 16 KiB bound, prerequisite and ownership
failures, and the two launcher failure categories.
"""

import datetime as dt
import typing as typ
import uuid

import falcon
import pytest

from episodic.api.generation_serializers import serialize_generation_run
from episodic.api.resources.generation_runs_create_support import (
    _parse_create_request,
    _validate_quality_request,
)
from episodic.api.source_idempotency import IdempotentResponse, _encode_outcome
from episodic.canonical.domain import GenerationRunStatus, IntakeState
from episodic.canonical.domain_generation import GenerationRun
from episodic.canonical.generation_quality import QaStatus, QualityMode
from episodic.canonical.idempotency_service import canonical_json_bytes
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
        ("template_id", 12345678901234567890123456789012),
        ("template_id", None),
        ("prompt_overrides", ["tone"]),
        ("prompt_overrides", None),
        ("budget_hints", ["tokens"]),
        ("budget_hints", None),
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


#: Largest accepted canonical request body, matching the endpoint contract.
_MAX_REQUEST_BYTES = 16 * 1024
#: Largest stored idempotency outcome, matching the transport helper.
_MAX_OUTCOME_BYTES = 64 * 1024
_BUDGET_RUN_ID = uuid.UUID("018f0c2a-0000-7000-8000-0000000000b1")
_BUDGET_EPISODE_ID = uuid.UUID("018f0c2a-0000-7000-8000-0000000000b2")
_BUDGET_SOURCE_ID = uuid.UUID("018f0c2a-0000-7000-8000-0000000000b3")
_BUDGET_NOW = dt.datetime(2026, 8, 8, 9, 0, tzinfo=dt.UTC)


def _encoded_outcome_size(payload: dict[str, object]) -> tuple[int, int]:
    """Return the canonical request and stored outcome sizes for a payload."""
    request = _parse_create_request(payload)
    request = _validate_quality_request(
        request,
        payload,
        frozenset({QualityMode.DRAFT_WITHOUT_QA}),
    )
    run = GenerationRun(
        id=_BUDGET_RUN_ID,
        episode_id=_BUDGET_EPISODE_ID,
        source_bundle_id=_BUDGET_SOURCE_ID,
        actor="principal-a",
        status=GenerationRunStatus.PENDING,
        current_node=None,
        budget_snapshot=request.budget_snapshot,
        configuration={
            **request.configuration,
            "_episodic_generation_scope": {
                "creation": "episode_regeneration",
                "episode_id": str(_BUDGET_EPISODE_ID),
            },
        },
        created_at=_BUDGET_NOW,
        updated_at=_BUDGET_NOW,
        started_at=None,
        ended_at=None,
        error_message=None,
        quality_mode=QualityMode.DRAFT_WITHOUT_QA,
        qa_status=QaStatus.SKIPPED,
        skip_qa_rationale=request.skip_qa_rationale,
    )
    response = IdempotentResponse(
        falcon.HTTP_202,
        serialize_generation_run(run),
        location=f"/v1/generation-runs/{run.id}",
        retry_after="1",
    )
    return (
        len(canonical_json_bytes(payload)),
        len(_encode_outcome(response)),
    )


def _payload_at_exact_limit(escape_prefix: str) -> dict[str, object]:
    """Return a create payload whose canonical encoding is exactly 16 KiB."""
    base = episode_payload(prompt_overrides={"notes": escape_prefix})
    overhead = len(canonical_json_bytes(base))
    filler = _MAX_REQUEST_BYTES - overhead
    assert filler > 0, overhead
    return episode_payload(prompt_overrides={"notes": escape_prefix + "x" * filler})


@pytest.mark.parametrize(
    "escape_prefix",
    ['"', "\\", "\x01", 'a"b\\c\x02'],
)
def test_exact_limit_request_fits_the_stored_response_budget(
    escape_prefix: str,
) -> None:
    """An exactly 16 KiB body, including escaped characters, fits the outcome budget."""
    request_bytes, outcome_bytes = _encoded_outcome_size(
        _payload_at_exact_limit(escape_prefix)
    )

    assert request_bytes == _MAX_REQUEST_BYTES, request_bytes
    assert outcome_bytes <= _MAX_OUTCOME_BYTES, outcome_bytes


@pytest.mark.asyncio
async def test_non_finite_numbers_are_rejected_before_creation(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A non-finite JSON number cannot be canonically encoded."""
    seeded = await seed_regenerable_episode(session_factory)
    body = (
        '{"quality_mode": "draft_without_qa",'
        ' "skip_qa_rationale": "Non-finite.",'
        ' "budget_hints": {"max_tokens": 1e400}}'
    )
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        response = await client.post(
            f"/v1/episodes/{seeded.episode_id}/generation-runs",
            headers={
                "Content-Type": "application/json",
                "Idempotency-Key": "episode-key",
            },
            content=body,
        )

    assert response.status_code == 400, response.text
    assert response.json()["details"]["field"] == "body", response.text

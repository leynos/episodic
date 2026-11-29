"""Snapshot representations for the generation-run REST surface.

The fixtures pin identifiers and timestamps, so a changed wire field, enum
value or timestamp format is visible as a snapshot diff rather than hidden
behind normalising equalities.
"""

import datetime as dt
import typing as typ
import uuid

import falcon
from syrupy.assertion import SnapshotAssertion  # ruff: ignore[typing-only-third-party-import]  # pytest resolves fixture annotations at runtime.

from episodic.api.errors import serialize_http_error
from episodic.api.generation_serializers import (
    serialize_generation_checkpoint,
    serialize_generation_run,
)
from episodic.api.resources.generation_runs_errors import (
    _generation_prerequisite_conflict,
)
from episodic.canonical.domain import Checkpoint, CheckpointStatus
from episodic.canonical.domain_enums import CheckpointAction, GenerationRunStatus
from episodic.canonical.domain_generation import GenerationRun
from episodic.canonical.generation_quality import QaStatus, QualityMode
from tests.snapshot_redaction import redact_snapshot_uuids

NOW = dt.datetime(2026, 8, 7, 12, 0, tzinfo=dt.UTC)
RUN_ID = uuid.UUID("018f0c2a-0000-7000-8000-0000000000a1")
EPISODE_ID = uuid.UUID("018f0c2a-0000-7000-8000-0000000000a2")
SOURCE_ID = uuid.UUID("018f0c2a-0000-7000-8000-0000000000a3")
CHECKPOINT_ID = uuid.UUID("018f0c2a-0000-7000-8000-0000000000a4")
FAILED_RUN_ID = uuid.UUID("018f0c2a-0000-7000-8000-0000000000a5")


def _run(
    *,
    status: GenerationRunStatus,
    configuration: dict[str, object],
    run_id: uuid.UUID = RUN_ID,
) -> GenerationRun:
    """Build one deterministic run for the snapshot fixtures."""
    terminal = status.is_terminal()
    return GenerationRun(
        id=run_id,
        episode_id=EPISODE_ID,
        source_bundle_id=SOURCE_ID,
        actor="principal-a",
        status=status,
        current_node=None if terminal else "draft",
        budget_snapshot={"max_tokens": 900},
        configuration=configuration,
        created_at=NOW,
        updated_at=NOW,
        started_at=NOW,
        ended_at=NOW if terminal else None,
        error_message=None,
        quality_mode=QualityMode.DRAFT_WITHOUT_QA,
        qa_status=QaStatus.SKIPPED,
        skip_qa_rationale="Snapshot rationale.",
    )


def test_pending_run_representation_snapshot(snapshot: SnapshotAssertion) -> None:
    """Snapshot a pending run as the REST representation returns it."""
    run = _run(
        status=GenerationRunStatus.PENDING,
        configuration={
            "prompt_overrides": {"tone": "warm"},
            "_episodic_generation_scope": {
                "creation": "episode_regeneration",
                "episode_id": str(EPISODE_ID),
            },
        },
    )

    assert redact_snapshot_uuids(serialize_generation_run(run)) == snapshot, (
        "pending run representation changed"
    )


def test_terminal_run_representation_snapshot(snapshot: SnapshotAssertion) -> None:
    """Snapshot a succeeded run with its terminal lifecycle fields."""
    run = _run(
        status=GenerationRunStatus.SUCCEEDED,
        configuration={"template_id": "018f0c2a-0000-7000-8000-0000000000a6"},
    )

    assert redact_snapshot_uuids(serialize_generation_run(run)) == snapshot, (
        "terminal run representation changed"
    )


def test_episode_collection_representation_snapshot(
    snapshot: SnapshotAssertion,
) -> None:
    """Snapshot the collection envelope with its ordering and total."""
    pending = _run(status=GenerationRunStatus.PENDING, configuration={})
    failed = _run(
        status=GenerationRunStatus.FAILED,
        configuration={},
        run_id=FAILED_RUN_ID,
    )
    collection = {
        "items": [serialize_generation_run(pending), serialize_generation_run(failed)],
        "limit": 20,
        "offset": 0,
        "total": 2,
    }

    assert redact_snapshot_uuids(collection) == snapshot, (
        "collection representation changed"
    )


def test_resolved_checkpoint_representation_snapshot(
    snapshot: SnapshotAssertion,
) -> None:
    """Snapshot a resolved review checkpoint."""
    checkpoint = Checkpoint(
        id=CHECKPOINT_ID,
        generation_run_id=RUN_ID,
        node="review",
        prompt="Approve the draft?",
        options=("approve", "request_changes", "edit"),
        status=CheckpointStatus.RESPONDED,
        created_at=NOW,
        responded_at=NOW,
        responded_by="principal-a",
        response_action=CheckpointAction.APPROVE,
        response_payload={"notes": "Looks good."},
    )

    rendered = redact_snapshot_uuids(serialize_generation_checkpoint(checkpoint))
    assert rendered == snapshot, "checkpoint representation changed"


def test_error_envelope_representation_snapshot(
    snapshot: SnapshotAssertion,
) -> None:
    """Snapshot the stable error envelope for a prerequisite conflict."""
    response = falcon.Response()
    serialize_http_error(
        typ.cast("falcon.Request", None),
        response,
        _generation_prerequisite_conflict(),
    )

    assert response.media == snapshot, "error envelope representation changed"

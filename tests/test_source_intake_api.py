"""Integration tests for the source-intake REST workflow."""

import typing as typ

import pytest

from tests.fixtures.source_intake_api import (
    TextUploadRequest,
    create_series_profile,
    post_text_upload,
    source_intake_client,
)

if typ.TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from syrupy.assertion import SnapshotAssertion


@pytest.mark.asyncio
async def test_source_intake_upload_job_and_attach_flow(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """Client can upload bytes, create a job, attach the upload, and poll ready."""
    async with source_intake_client(session_factory, tmp_path) as client:
        profile_id = await create_series_profile(client)
        upload_response = await post_text_upload(
            client,
            TextUploadRequest(
                key="upload-key",
                payload=b"hello\n",
                metadata='{"language":"en"}',
            ),
        )
        assert upload_response.status_code == 201, upload_response.text
        replay_response = await post_text_upload(
            client,
            TextUploadRequest(
                key="upload-key",
                payload=b"hello\n",
                metadata='{"language":"en"}',
            ),
        )
        job_response = await client.post(
            "/v1/ingestion-jobs",
            headers={"Idempotency-Key": "job-key"},
            json={"series_profile_id": profile_id, "target_episode_id": None},
        )
        assert job_response.status_code == 201, "Expected values to match"
        source_response = await client.post(
            f"/v1/ingestion-jobs/{job_response.json()['id']}/sources",
            headers={"Idempotency-Key": "source-key"},
            json={
                "type": "upload",
                "upload_id": upload_response.json()["id"],
                "source_type": "research_paper",
                "weight": 1.0,
                "metadata": {"language": "en"},
            },
        )
        status_response = await client.get(
            f"/v1/ingestion-jobs/{job_response.json()['id']}"
        )

    assert replay_response.status_code == 201, "Expected values to match"
    assert replay_response.json() == upload_response.json(), "Expected values to match"
    assert upload_response.json()["content_hash"].startswith("sha256:"), (
        "Expected value to have the required prefix"
    )
    assert job_response.json()["intake_state"] == "awaiting_sources", (
        "Expected values to match"
    )
    assert source_response.status_code == 201, "Expected values to match"
    assert source_response.json()["upload_id"] == upload_response.json()["id"], (
        "Expected values to match"
    )
    assert status_response.status_code == 200, "Expected values to match"
    assert status_response.json()["intake_state"] == "ready_for_generation", (
        "Expected values to match"
    )


@pytest.mark.asyncio
async def test_source_intake_idempotency_conflict(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """Same idempotency key with different upload body returns 409."""
    async with source_intake_client(session_factory, tmp_path) as client:
        first_request = TextUploadRequest(key="conflict-key", payload=b"hello\n")
        second_request = TextUploadRequest(key="conflict-key", payload=b"bye\n")
        first = await post_text_upload(client, first_request)
        second = await post_text_upload(client, second_request)

    assert first.status_code == 201, first.text
    assert second.status_code == 409, "Expected values to match"
    assert second.json()["code"] == "idempotency_conflict", "Expected values to match"


@pytest.mark.asyncio
async def test_source_intake_idempotency_is_scoped_by_authorized_principal(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """The authorization principal scopes idempotency records for upload replay."""
    async with source_intake_client(
        session_factory,
        tmp_path,
        headers={},
    ) as client:
        principal_a_request = TextUploadRequest(
            key="principal-key",
            payload=b"same\n",
            authorization="principal-a",
        )
        principal_b_request = TextUploadRequest(
            key="principal-key",
            payload=b"same\n",
            authorization="principal-b",
        )
        first = await post_text_upload(client, principal_a_request)
        second = await post_text_upload(client, principal_b_request)
        replay = await post_text_upload(client, principal_a_request)

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert replay.status_code == 201, replay.text
    assert first.json()["id"] != second.json()["id"], "Expected values to differ"
    assert replay.json()["id"] == first.json()["id"], "Expected values to match"


@pytest.mark.asyncio
async def test_source_intake_response_envelope_snapshot(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    snapshot: SnapshotAssertion,
) -> None:
    """Snapshot stable fields from source-intake response envelopes."""
    async with source_intake_client(session_factory, tmp_path) as client:
        profile_id = await create_series_profile(client)
        upload_response = await post_text_upload(
            client,
            TextUploadRequest(key="snapshot-upload-key", payload=b"snapshot\n"),
        )
        job_response = await client.post(
            "/v1/ingestion-jobs",
            headers={"Idempotency-Key": "snapshot-job-key"},
            json={"series_profile_id": profile_id, "target_episode_id": None},
        )
        source_response = await client.post(
            f"/v1/ingestion-jobs/{job_response.json()['id']}/sources",
            headers={"Idempotency-Key": "snapshot-source-key"},
            json={
                "type": "upload",
                "upload_id": upload_response.json()["id"],
                "source_type": "research_paper",
                "weight": 0.75,
                "metadata": {"language": "en"},
            },
        )
        status_response = await client.get(
            f"/v1/ingestion-jobs/{job_response.json()['id']}"
        )

    assert upload_response.status_code == 201, upload_response.text
    assert job_response.status_code == 201, job_response.text
    assert source_response.status_code == 201, source_response.text
    assert status_response.status_code == 200, status_response.text
    response_envelopes = {
        "upload": _stable_upload_fields(upload_response.json()),
        "job": _stable_job_fields(job_response.json()),
        "source": _stable_source_fields(source_response.json()),
        "status": _stable_job_fields(status_response.json()),
    }
    assert response_envelopes == snapshot, "actual output must match snapshot"


def _stable_upload_fields(payload: dict[str, object]) -> dict[str, object]:
    """Return the stable upload fields that define the public response shape."""
    content_hash = typ.cast("str", payload["content_hash"])
    return {
        "state": payload["state"],
        "content_hash_algorithm": content_hash.split(":", maxsplit=1)[0],
        "content_type": payload["content_type"],
        "size_bytes": payload["size_bytes"],
        "metadata": payload["metadata"],
    }


def _stable_job_fields(payload: dict[str, object]) -> dict[str, object]:
    """Return stable ingestion-job response fields."""
    return {
        "status": payload["status"],
        "intake_state": payload["intake_state"],
        "next_poll_after_seconds": payload.get("next_poll_after_seconds"),
    }


def _stable_source_fields(payload: dict[str, object]) -> dict[str, object]:
    """Return stable source-attachment response fields."""
    return {
        "type": payload["type"],
        "source_type": payload["source_type"],
        "weight": payload["weight"],
        "source_uri": payload["source_uri"],
        "metadata": payload["metadata"],
    }

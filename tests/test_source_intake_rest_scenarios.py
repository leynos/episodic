"""Named REST scenarios for uploads and ingestion-job collections.

These run through the helpers in ``tests.test_source_intake_api_contract_support``
on the py-pglite ``session_factory`` (skipped under ``EPISODIC_TEST_DB=sqlite``).
They cover the documented upload media types, which must return ready metadata
that matches a re-fetch; job creation replay with a 409 for a changed body; and
ingestion-job listing, where profile and state filters apply before pagination.
"""

import hashlib
import typing as typ

import pytest

from tests.steps.source_intake_api_helpers import create_ingestion_job_response
from tests.test_source_intake_api_contract_support import (
    _create_ingestion_job,
    _create_series_profile,
    _post_attach_source,
    _post_text_upload,
    _source_intake_client,
    _source_uri_payload,
)

if typ.TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type",
    [
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "text/plain",
        "text/markdown",
        "text/html",
    ],
    ids=("pdf", "docx", "plain-text", "markdown", "html"),
)
async def test_upload_accepts_documented_content_type(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    content_type: str,
) -> None:
    """Each documented media type produces retrievable ready upload metadata."""
    payload = b"Source intake stores opaque document bytes.\n"
    async with _source_intake_client(session_factory, tmp_path) as client:
        created = await _post_text_upload(
            client,
            key="accepted-content-type",
            payload=payload,
            content_type=content_type,
        )
        assert created.status_code == 201, created.text
        upload = created.json()
        fetched = await client.get(f"/v1/uploads/{upload['id']}")

    assert upload["state"] == "ready", created.text
    assert upload["content_type"] == content_type, created.text
    assert upload["size_bytes"] == len(payload), created.text
    assert upload["content_hash"] == f"sha256:{hashlib.sha256(payload).hexdigest()}", (
        created.text
    )
    assert fetched.status_code == 200, fetched.text
    assert fetched.json() == upload, fetched.text


@pytest.mark.asyncio
async def test_ingestion_job_creation_replays_without_creating_a_duplicate(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """Repeated create returns the original job and a changed body conflicts."""
    async with _source_intake_client(session_factory, tmp_path) as client:
        profile_id = await _create_series_profile(client)
        other_profile_id = await _create_series_profile(client)
        key = "job-create-replay"
        created = await create_ingestion_job_response(client, profile_id, key)
        replay = await create_ingestion_job_response(client, profile_id, key)
        conflict = await create_ingestion_job_response(client, other_profile_id, key)
        listed = await client.get("/v1/ingestion-jobs")

    assert created.status_code == 201, created.text
    job = created.json()
    assert job["series_profile_id"] == profile_id, created.text
    assert job["target_episode_id"] is None, created.text
    assert job["intake_state"] == "awaiting_sources", created.text
    assert replay.status_code == 201, replay.text
    assert replay.json() == job, replay.text
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "idempotency_conflict", conflict.text
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 1, listed.text
    assert listed.json()["items"] == [job], listed.text


@pytest.mark.asyncio
async def test_ingestion_job_listing_filters_before_paginating(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """Profile and state filters constrain the results and total across pages."""
    async with _source_intake_client(session_factory, tmp_path) as client:
        profile_id = await _create_series_profile(client)
        first_id = await _create_ingestion_job(client, profile_id)
        other_profile_id = await _create_series_profile(client)
        await _create_ingestion_job(client, other_profile_id)
        ready_id = await _create_ingestion_job(client, profile_id)
        attached = await _post_attach_source(
            client,
            ready_id,
            idempotency_key="listed-ready-job-source",
            payload=_source_uri_payload(),
        )
        assert attached.status_code == 201, attached.text
        second_id = await _create_ingestion_job(client, profile_id)

        params = {
            "series_profile_id": profile_id,
            "intake_state": "awaiting_sources",
            "limit": "1",
        }
        first_page = await client.get("/v1/ingestion-jobs", params=params)
        second_page = await client.get(
            "/v1/ingestion-jobs", params={**params, "offset": "1"}
        )

    for offset, (page, expected_id) in enumerate((
        (first_page, first_id),
        (second_page, second_id),
    )):
        assert page.status_code == 200, page.text
        result = page.json()
        assert (result["total"], result["limit"], result["offset"]) == (2, 1, offset), (
            page.text
        )
        assert [item["id"] for item in result["items"]] == [expected_id], page.text

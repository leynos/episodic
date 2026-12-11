"""Verify the ADR 015 fingerprint at the multipart HTTP boundary."""

import hashlib
import json
import typing as typ

import pytest
import sqlalchemy as sa

from episodic.canonical.storage.source_intake_models import IdempotencyRecordModel
from tests.fixtures.source_intake_api import source_intake_client

if typ.TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant",
    [
        ("text/plain", None, b"hello\n", True),
        ("text/markdown", None, b"hello\n", False),
        (
            "text/plain",
            "5891b5b522d5df086d0ff0b110fbd9d21bb4fc7163af34d08286a2e846f6be03",
            b"hello\n",
            False,
        ),
        ("text/plain", None, b"hello!", False),
    ],
)
async def test_upload_persists_adr_multipart_fingerprint(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    variant: tuple[str, str | None, bytes, bool],
) -> None:
    """Store the worked vector and distinguish changes to bytes and metadata."""
    content_type, declared_sha256, payload, is_example = variant
    key = "adr-015-multipart"
    data = {"content_type": content_type, "declared_size": str(len(payload))}
    if declared_sha256 is not None:
        data["declared_sha256"] = declared_sha256

    async with source_intake_client(session_factory, tmp_path) as client:
        response = await client.post(
            "/v1/uploads",
            headers={"Idempotency-Key": key},
            data=data,
            files={"file": ("source.txt", payload, content_type)},
        )
    assert response.status_code == 201, response.text

    async with session_factory() as session:
        fingerprint = await session.scalar(
            sa.select(IdempotencyRecordModel.body_hash).where(
                IdempotencyRecordModel.idempotency_key == key
            )
        )
    example = "b80f8d35a5298a757877270595160d69334f21e902f94ad2775bda2e8c9d6d12"
    assert fingerprint is not None, "The upload must persist its fingerprint"
    assert (fingerprint == example) is is_example, (
        "Only the original ADR request should produce its fingerprint"
    )


@pytest.mark.asyncio
async def test_upload_persists_declared_size_in_fingerprint(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    """A non-default declared size must reach the persisted fingerprint."""
    payload = b"hello!\n"
    body_sha256 = hashlib.sha256(payload).hexdigest()
    metadata: dict[str, object] = {
        "content_type": "text/plain",
        "declared_sha256": None,
        "declared_size": 7,
    }
    canonical = json.dumps(
        metadata,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    expected = hashlib.sha256(f"{body_sha256}:{canonical}".encode()).hexdigest()
    key = "adr-015-declared-size"

    async with source_intake_client(session_factory, tmp_path) as client:
        response = await client.post(
            "/v1/uploads",
            headers={"Idempotency-Key": key},
            data={"content_type": "text/plain", "declared_size": "7"},
            files={"file": ("source.txt", payload, "text/plain")},
        )
    assert response.status_code == 201, response.text

    async with session_factory() as session:
        fingerprint = await session.scalar(
            sa.select(IdempotencyRecordModel.body_hash).where(
                IdempotencyRecordModel.idempotency_key == key
            )
        )

    example = "b80f8d35a5298a757877270595160d69334f21e902f94ad2775bda2e8c9d6d12"
    assert fingerprint is not None, "The upload must persist its fingerprint"
    assert fingerprint == expected, (
        "The endpoint must hash the declared size it received"
    )
    assert expected != example, "A seven-byte upload must differ from the ADR vector"

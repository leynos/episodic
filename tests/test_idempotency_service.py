"""Tests for source-intake idempotency fingerprint helpers."""

import hashlib
import typing as typ

from episodic.canonical.idempotency_service import multipart_request_hash
from episodic.json_canonicalization import canonical_json_bytes

if typ.TYPE_CHECKING:
    from episodic.canonical.domain import JsonMapping


def test_canonical_json_bytes_are_sorted_and_compact() -> None:
    """Canonical JSON should be stable across input key order."""
    first = canonical_json_bytes({"b": 2, "a": 1})
    second = canonical_json_bytes({"a": 1, "b": 2})

    assert first == b'{"a":1,"b":2}', "Expected values to match"
    assert first == second, "Expected values to match"


def test_multipart_request_hash_matches_adr_015_worked_vector() -> None:
    """Pin the ADR 015 multipart fingerprint worked example."""
    body_sha256 = hashlib.sha256(b"hello\n").hexdigest()

    metadata: JsonMapping = {
        "content_type": "text/plain",
        "declared_sha256": None,
        "declared_size": 6,
        "ignored": "not part of the operation allowlist",
    }
    result = multipart_request_hash(
        "upload.create",
        body_sha256=body_sha256,
        metadata=metadata,
    )

    assert body_sha256 == (
        "5891b5b522d5df086d0ff0b110fbd9d21bb4fc7163af34d08286a2e846f6be03"
    ), "Expected values to match"
    assert (
        result == "b80f8d35a5298a757877270595160d69334f21e902f94ad2775bda2e8c9d6d12"
    ), "Expected values to match"

    assert result != multipart_request_hash(
        "upload.create",
        body_sha256=body_sha256,
        metadata={**metadata, "declared_size": 7},
    ), "The fingerprint must distinguish a different declared size"

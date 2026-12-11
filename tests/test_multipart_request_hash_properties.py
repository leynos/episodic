"""Property-based checks for the multipart request fingerprint recipe.

The ADR 015 fingerprint is SHA-256 over the streamed body hash and the
canonical JSON of the allowlisted metadata. These properties exercise
inputs beyond the pinned worked vector: changes to any allowlisted field
or the body hash must always change the fingerprint, while metadata
outside the allowlist must never affect it.
"""

import re
import typing as typ

import pytest
from hypothesis import given
from hypothesis import strategies as st

from episodic.canonical.idempotency_service import (
    MULTIPART_BODY_HASH_METADATA,
    multipart_request_hash,
)

if typ.TYPE_CHECKING:
    from episodic.canonical.domain import JsonMapping

_ALLOWLISTED_FIELDS = sorted(MULTIPART_BODY_HASH_METADATA["upload.create"])
_ALLOWLIST = frozenset(_ALLOWLISTED_FIELDS)
_SHA256_HEX = st.text(alphabet="0123456789abcdef", min_size=64, max_size=64)
_JSON_SCALAR = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-(2**53), max_value=2**53),
    st.text(),
)
_ALLOWLISTED_METADATA = st.dictionaries(
    st.sampled_from(_ALLOWLISTED_FIELDS), _JSON_SCALAR, max_size=3
)
_NON_ALLOWLISTED_KEY = st.text(min_size=1).filter(lambda key: key not in _ALLOWLIST)
_NON_ALLOWLISTED_METADATA = st.dictionaries(
    _NON_ALLOWLISTED_KEY, _JSON_SCALAR, max_size=4
)
# Distinct values per allowlisted field, so a change must alter the material.
_FIELD_VALUES: dict[str, st.SearchStrategy[object]] = {
    "content_type": st.text(min_size=1),
    "declared_size": st.integers(min_value=0, max_value=2**53),
    "declared_sha256": st.one_of(st.none(), _SHA256_HEX),
}
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")


@pytest.mark.parametrize("field", _ALLOWLISTED_FIELDS)
def test_allowlisted_metadata_change_changes_fingerprint(field: str) -> None:
    """Changing any allowlisted field must change the fingerprint."""
    values = _FIELD_VALUES[field]
    pair = st.tuples(values, values).filter(lambda pair: pair[0] != pair[1])

    @given(body_sha256=_SHA256_HEX, pair=pair)
    def _check(body_sha256: str, pair: tuple[object, object]) -> None:
        """Assert the generated values produce different fingerprints."""
        first, second = pair
        base = multipart_request_hash(
            "upload.create", body_sha256=body_sha256, metadata={field: first}
        )
        changed = multipart_request_hash(
            "upload.create", body_sha256=body_sha256, metadata={field: second}
        )
        assert changed != base, f"{field} must distinguish {first!r} from {second!r}"

    _check()


@given(body_sha256=_SHA256_HEX, data=st.data())
def test_body_hash_change_changes_fingerprint(
    body_sha256: str, data: st.DataObject
) -> None:
    """Changing the streamed body hash must change the fingerprint."""
    other = data.draw(_SHA256_HEX.filter(lambda value: value != body_sha256))
    metadata: JsonMapping = {
        "content_type": "text/plain",
        "declared_sha256": None,
        "declared_size": 6,
    }

    assert multipart_request_hash(
        "upload.create", body_sha256=body_sha256, metadata=metadata
    ) != multipart_request_hash(
        "upload.create", body_sha256=other, metadata=metadata
    ), "The fingerprint must distinguish different body hashes"


@given(
    body_sha256=_SHA256_HEX,
    metadata=_ALLOWLISTED_METADATA,
    extra=_NON_ALLOWLISTED_METADATA,
)
def test_non_allowlisted_metadata_does_not_change_fingerprint(
    body_sha256: str,
    metadata: dict[str, object],
    extra: dict[str, object],
) -> None:
    """Metadata outside the operation allowlist is ignored."""
    base = multipart_request_hash(
        "upload.create", body_sha256=body_sha256, metadata=metadata
    )
    augmented = multipart_request_hash(
        "upload.create", body_sha256=body_sha256, metadata={**metadata, **extra}
    )

    assert augmented == base, "Only allowlisted metadata may affect the fingerprint"


@given(body_sha256=_SHA256_HEX, metadata=_ALLOWLISTED_METADATA)
def test_operation_without_allowlist_ignores_metadata(
    body_sha256: str,
    metadata: dict[str, object],
) -> None:
    """An operation with no allowlist must ignore all metadata."""
    with_metadata = multipart_request_hash(
        "unmapped.operation", body_sha256=body_sha256, metadata=metadata
    )
    without_metadata = multipart_request_hash(
        "unmapped.operation", body_sha256=body_sha256, metadata={}
    )

    assert with_metadata == without_metadata, (
        "An unmapped operation has no metadata allowlist"
    )


@given(body_sha256=_SHA256_HEX, metadata=_ALLOWLISTED_METADATA)
def test_fingerprint_is_a_deterministic_sha256_digest(
    body_sha256: str, metadata: dict[str, object]
) -> None:
    """The fingerprint is a stable lowercase SHA-256 digest."""
    fingerprint = multipart_request_hash(
        "upload.create", body_sha256=body_sha256, metadata=metadata
    )

    assert _FINGERPRINT.fullmatch(fingerprint), "Expected a lowercase SHA-256 digest"
    assert fingerprint == multipart_request_hash(
        "upload.create", body_sha256=body_sha256, metadata=metadata
    ), "The fingerprint must be deterministic"

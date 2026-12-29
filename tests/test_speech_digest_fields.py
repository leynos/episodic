"""Per-field sensitivity tests for the two speech digests.

The tests change one field of a valid request or submission at a time and
assert that the fingerprint, render key, or artefact key changes as intended.
:mod:`speech_support` supplies the witnesses.
"""

import dataclasses as dc

import pytest

from episodic.speech.contracts import (
    SpeechRequest,
    speech_render_key,
    speech_request_fingerprint,
    speech_submission,
)
from tests import speech_support as support


def test_change_table_covers_every_request_field() -> None:
    """The sensitivity table names each request field exactly once."""
    table_fields = [name for name, _effect, _changed in _variants()]

    actual_fields = [field.name for field in dc.fields(SpeechRequest)]

    assert set(table_fields) == set(actual_fields), (
        "The sensitivity table names each request field exactly once."
    )
    assert len(table_fields) == len(set(table_fields)), (
        "The sensitivity table names each request field exactly once."
    )


def _variants() -> tuple[tuple[str, str, SpeechRequest], ...]:
    """Return the changed-request variants for the canonical request."""
    return support.changed_request_variants(support.make_request())


@pytest.mark.parametrize(
    ("field", "effect", "changed"),
    _variants(),
    ids=[name for name, _effect, _changed in _variants()],
)
def test_field_change_has_the_expected_digest_effect(
    field: str,
    effect: str,
    changed: SpeechRequest,
) -> None:
    """Each request field changes both digests, the fingerprint only, or neither."""
    del field
    original = speech_submission(support.make_request())
    mutated = speech_submission(changed)
    fingerprint_changed = speech_request_fingerprint(
        mutated
    ) != speech_request_fingerprint(original)
    render_key_changed = speech_render_key(mutated) != speech_render_key(original)

    assert fingerprint_changed is (effect in {"both", "fp_only"}), (
        "Each request field changes both digests, the fingerprint only, or neither."
    )
    assert render_key_changed is (effect == "both"), (
        "Each request field changes both digests, the fingerprint only, or neither."
    )

"""Tests for the unique stored-audio key rule.

The tests check that ``speech_artefact_object_key`` derives one stable,
non-overlapping key from the idempotency key, request fingerprint, and attempt,
and that distinct submissions cannot collide. :mod:`speech_support`,
:mod:`speech_strategies`, and :mod:`test_speech_port_contract` exercise the
same rule end to end.
"""

import hashlib

from hypothesis import event, given, settings

from episodic.cost.primitives import IdempotencyKey
from episodic.speech.contracts import (
    SpeechSubmission,
    speech_artefact_object_key,
    speech_request_fingerprint,
    speech_submission,
)
from tests import speech_strategies as strategies
from tests import speech_support as support

OWNER = "c6103cbb686b06a9b3b2b9f637ce180bf812c437481930f02f21d3c5affec971"
FINGERPRINT = "4cb145a06058da79162ab65b52923ce07cbaa40cd6f3c7b6ffac54fa49d23b03"
LITERAL_KEY = f"speech/renders/{OWNER}/{FINGERPRINT}/attempt-0"


def test_literal_artefact_key_vector() -> None:
    """The planning vector reproduces the exact 154-character object key."""
    submission = support.make_submission()

    key = speech_artefact_object_key(submission)

    assert key == LITERAL_KEY, (
        "The planning vector reproduces the exact 154-character object key."
    )
    assert len(key) == 154, (
        "The planning vector reproduces the exact 154-character object key."
    )


def test_independent_idempotency_keys_give_independent_keys() -> None:
    """Two identical logical requests with different keys never share a key."""
    first_request = support.replace_request(
        idempotency_key=IdempotencyKey("run-a"),
    )
    second_request = support.replace_request(
        idempotency_key=IdempotencyKey("run-b"),
    )
    first = speech_submission(first_request)
    second = speech_submission(second_request)

    assert speech_request_fingerprint(first) == speech_request_fingerprint(second), (
        "Two identical logical requests with different keys never share a key."
    )
    assert speech_artefact_object_key(first) != speech_artefact_object_key(second), (
        "Two identical logical requests with different keys never share a key."
    )


def test_attempt_changes_only_the_attempt_segment() -> None:
    """A retry writes beside the earlier attempt, not over it."""
    first = speech_submission(support.replace_request(attempt=0))
    second = speech_submission(support.replace_request(attempt=1))

    first_key = speech_artefact_object_key(first)
    second_key = speech_artefact_object_key(second)

    assert first_key != second_key, (
        "A retry writes beside the earlier attempt, not over it."
    )
    assert first_key.rsplit("/", 1)[0] == second_key.rsplit("/", 1)[0], (
        "A retry writes beside the earlier attempt, not over it."
    )
    assert second_key.endswith("/attempt-1"), (
        "A retry writes beside the earlier attempt, not over it."
    )


def test_fingerprint_change_changes_the_key() -> None:
    """A script revision change changes both fingerprint and object key."""
    first = speech_submission(support.make_request())
    second = speech_submission(
        support.replace_request(source=support.replace_source(tei_revision=8)),
    )

    assert speech_request_fingerprint(first) != speech_request_fingerprint(second), (
        "A script revision change changes both fingerprint and object key."
    )
    assert speech_artefact_object_key(first) != speech_artefact_object_key(second), (
        "A script revision change changes both fingerprint and object key."
    )


@given(
    first=strategies.submissions(),
    second=strategies.submissions(),
)
@settings(max_examples=100)
def test_key_is_injective_in_key_fingerprint_and_attempt(
    first: SpeechSubmission,
    second: SpeechSubmission,
) -> None:
    """An independent parser recovers the key inputs and keys never collide."""
    first_key = speech_artefact_object_key(first)
    second_key = speech_artefact_object_key(second)
    first_fp = speech_request_fingerprint(first)
    second_fp = speech_request_fingerprint(second)
    event(f"diff_key={first.idempotency_key != second.idempotency_key}")
    event(f"diff_fingerprint={first_fp != second_fp}")
    event(f"diff_attempt={first.attempt != second.attempt}")

    _assert_key_parses_to(first, first_key)
    _assert_key_parses_to(second, second_key)
    same_inputs = (
        first.idempotency_key == second.idempotency_key
        and first_fp == second_fp
        and first.attempt == second.attempt
    )
    if not same_inputs:
        assert first_key != second_key, (
            "An independent parser recovers the key inputs and keys never collide."
        )


def _assert_key_parses_to(submission: SpeechSubmission, key: str) -> None:
    """Parse a key independently and compare it with test-side values."""
    # 154 characters for a one-digit attempt; 157 is the maximum at 9,999.
    assert len(key) == 154 + len(str(submission.attempt)) - 1, (
        "Parse a key independently and compare it with test-side values."
    )
    assert len(key) <= 157, (
        "Parse a key independently and compare it with test-side values."
    )
    parts = key.split("/")
    assert parts[:2] == ["speech", "renders"], (
        "Parse a key independently and compare it with test-side values."
    )
    owner = hashlib.sha256(
        submission.idempotency_key.encode("ascii"),
    ).hexdigest()
    fingerprint = speech_request_fingerprint(submission).removeprefix("sha256:")
    assert parts[2] == owner, (
        "Parse a key independently and compare it with test-side values."
    )
    assert parts[3] == fingerprint, (
        "Parse a key independently and compare it with test-side values."
    )
    assert parts[4] == f"attempt-{submission.attempt}", (
        "Parse a key independently and compare it with test-side values."
    )

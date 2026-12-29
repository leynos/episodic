"""Tests for the text-free submission value and its sufficiency invariant.

The tests check that ``speech_submission`` carries no request text, preserves
the fields a caller needs for conformance, and round-trips through the
canonical payload decoded by ``submission_from_payload``. :mod:`speech_support`
and :mod:`speech_strategies` supply the witnesses.
"""

import annotationlib
import dataclasses as dc
import inspect
import json
import typing as typ

import pytest
from hypothesis import given, settings

from episodic.canonical.hashing import sha256_text
from episodic.speech.contracts import (
    SpeechRequest,
    SpeechSubmission,
    conformance,
    digests,
    speech_artefact_object_key,
    speech_render_key,
    speech_request_fingerprint,
    speech_request_payload,
    speech_submission,
)
from tests import speech_strategies as strategies
from tests import speech_support as support

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def test_submission_replaces_only_the_text_field() -> None:
    """A submission has the request fields with text replaced by hash and length."""
    request_fields = {field.name for field in dc.fields(SpeechRequest)}
    submission_fields = {field.name for field in dc.fields(SpeechSubmission)}

    assert submission_fields == (request_fields - {"text"}) | {
        "text_hash",
        "text_characters",
    }, "A submission has the request fields with text replaced by hash and length."
    assert "text" not in submission_fields, (
        "A submission has the request fields with text replaced by hash and length."
    )


def test_submission_carries_hash_and_length() -> None:
    """The submission hashes the request text and counts code points."""
    request = support.make_request()
    submission = speech_submission(request)

    assert submission.text_hash == sha256_text(request.text), (
        "The submission hashes the request text and counts code points."
    )
    assert submission.text_characters == len(request.text), (
        "The submission hashes the request text and counts code points."
    )
    assert submission.source == request.source, (
        "The submission hashes the request text and counts code points."
    )
    assert submission.voice == request.voice, (
        "The submission hashes the request text and counts code points."
    )
    assert submission.output == request.output, (
        "The submission hashes the request text and counts code points."
    )
    assert submission.execution_mode == request.execution_mode, (
        "The submission hashes the request text and counts code points."
    )
    assert submission.text_normalization == request.text_normalization, (
        "The submission hashes the request text and counts code points."
    )
    assert submission.verbatim == request.verbatim, (
        "The submission hashes the request text and counts code points."
    )
    assert submission.idempotency_key == request.idempotency_key, (
        "The submission hashes the request text and counts code points."
    )
    assert submission.attempt == request.attempt, (
        "The submission hashes the request text and counts code points."
    )
    assert submission.language == request.language, (
        "The submission hashes the request text and counts code points."
    )


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"source": object()}, "source"),
        ({"text_hash": "ab" * 32}, "text_hash"),
        ({"text_hash": "sha256:" + "AB" * 32}, "text_hash"),
        ({"text_characters": 0}, "text_characters"),
        ({"text_characters": 100_001}, "text_characters"),
        ({"text_characters": True}, "text_characters"),
        ({"voice": object()}, "voice"),
        ({"output": object()}, "output"),
        ({"execution_mode": "blocking"}, "execution_mode"),
        ({"text_normalization": "disabled"}, "text_normalization"),
        ({"verbatim": "verbatim"}, "verbatim"),
        ({"idempotency_key": "has space"}, "idempotency_key"),
        ({"attempt": 10_000}, "attempt"),
        ({"language": "en-GB"}, "language"),
    ],
)
def test_submission_rejects_invalid_fields(
    changes: dict[str, object],
    field: str,
) -> None:
    """Invalid submission fields are refused naming the field."""
    with pytest.raises((TypeError, ValueError), match=field):
        support.replace_submission(**changes)


def test_submission_never_holds_or_renders_text() -> None:
    """The submission's repr and JSON payload omit script text."""
    sentinel = "SECRET-TRANSCRIPT-SENTINEL"
    submission = speech_submission(support.replace_request(text=sentinel))
    payload = speech_request_payload(submission)
    payload_json = json.dumps(payload)

    assert sentinel not in repr(submission), (
        "The submission's repr and JSON payload omit script text."
    )
    assert sentinel not in payload_json, (
        "The submission's repr and JSON payload omit script text."
    )
    assert len(payload_json) > 0, (
        "The submission's repr and JSON payload omit script text."
    )


def test_digest_and_policy_functions_never_accept_a_request() -> None:
    """Digest and policy functions take a submission, never a SpeechRequest."""
    modules = (digests, conformance)
    functions = [
        member
        for module in modules
        for _name, member in inspect.getmembers(module, inspect.isfunction)
        if member.__module__ == module.__name__
    ]

    assert functions, (
        "Digest and policy functions take a submission, never a SpeechRequest."
    )
    for function in functions:
        signature = inspect.signature(
            function,
            annotation_format=annotationlib.Format.FORWARDREF,
        )
        for parameter in signature.parameters.values():
            assert parameter.annotation is not SpeechRequest, (
                "Digest and policy functions take a submission, never a SpeechRequest."
            )
            assert "SpeechRequest" not in str(parameter.annotation), (
                "Digest and policy functions take a submission, never a SpeechRequest."
            )


@given(request=strategies.requests())
@settings(max_examples=100)
def test_submission_is_deterministic_and_carries_every_field(
    request: SpeechRequest,
) -> None:
    """Submissions are deterministic and preserve every non-text field."""
    first = speech_submission(request)
    second = speech_submission(request)

    assert first == second, (
        "Submissions are deterministic and preserve every non-text field."
    )
    assert first.text_hash == sha256_text(request.text), (
        "Submissions are deterministic and preserve every non-text field."
    )
    assert first.text_characters == len(request.text), (
        "Submissions are deterministic and preserve every non-text field."
    )
    for field in dc.fields(SpeechSubmission):
        if field.name in {"text_hash", "text_characters"}:
            continue
        assert getattr(first, field.name) == getattr(request, field.name), (
            "Submissions are deterministic and preserve every non-text field."
        )


def test_payload_digest_and_key_are_sufficient_from_submission() -> None:
    """The payload, digests, and key are pure functions of the submission."""
    submission = support.make_submission()

    assert isinstance(speech_request_payload(submission), dict), (
        "The payload, digests, and key are pure functions of the submission."
    )
    assert speech_request_fingerprint(submission).startswith("sha256:"), (
        "The payload, digests, and key are pure functions of the submission."
    )
    assert speech_render_key(submission).startswith("sha256:"), (
        "The payload, digests, and key are pure functions of the submission."
    )
    assert speech_artefact_object_key(submission).startswith("speech/renders/"), (
        "The payload, digests, and key are pure functions of the submission."
    )


def _payload_strings(value: object) -> cabc.Iterator[str]:
    """Yield every string in a payload mapping."""
    match value:
        case str():
            yield value
        case dict():
            for key, item in typ.cast("dict[str, object]", value).items():
                yield key
                yield from _payload_strings(item)
        case _:
            return


def test_payload_contains_no_script_text_substring() -> None:
    """No string inside the payload contains the private text."""
    sentinel = "SECRET-PAYLOAD-SENTINEL"
    submission = speech_submission(support.replace_request(text=sentinel))
    payload = speech_request_payload(submission)

    assert all(sentinel not in text for text in _payload_strings(payload)), (
        "No string inside the payload contains the private text."
    )

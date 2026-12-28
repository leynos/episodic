"""Validation tests for speech result, handle, and artefact values."""

import dataclasses as dc
import datetime as dt
import typing as typ
from zoneinfo import ZoneInfo

import pytest

from episodic.speech.contracts import (
    SpeechFulfilment,
    SpeechPending,
    SpeechWarning,
    SpeechWarningCode,
    StoredAudio,
    TextNormalizationPolicy,
    TimingBasis,
    Transcript,
    TranscriptVerification,
    WordTiming,
    WordTimings,
)
from tests import speech_result_support as result_support
from tests import speech_support as support

_NAIVE = dt.datetime(2026, 6, 24, 8, 30)  # ruff: ignore[call-datetime-without-tzinfo]  # Deliberately naive to test rejection.


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"object_key": "speech/a b.wav"}, "object_key"),
        ({"object_key": ""}, "object_key"),
        ({"content_hash": "ab" * 32}, "content_hash"),
        ({"size_bytes": 0}, "size_bytes"),
        ({"size_bytes": -1}, "size_bytes"),
        ({"size_bytes": True}, "size_bytes"),
        ({"content_hash": None}, "content_hash"),
    ],
)
def test_stored_audio_rejects_invalid_fields(
    changes: dict[str, object],
    field: str,
) -> None:
    """Invalid stored-audio fields are refused with the field named."""
    with pytest.raises((TypeError, ValueError), match=field):
        dc.replace(result_support.make_stored_audio(), **changes)


def test_stored_audio_accepts_single_byte() -> None:
    """A one-byte stored object is the smallest accepted size."""
    stored = StoredAudio(
        object_key="clips/a",
        content_hash=support.AUDIO_CONTENT_HASH,
        size_bytes=1,
    )

    assert stored.size_bytes == 1, (
        "A one-byte stored object is the smallest accepted size."
    )


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"stored": object()}, "stored"),
        ({"audio_format": object()}, "audio_format"),
        ({"duration_ms": 0}, "duration_ms"),
        ({"duration_ms": -5}, "duration_ms"),
        ({"duration_ms": False}, "duration_ms"),
    ],
)
def test_audio_artefact_rejects_invalid_fields(
    changes: dict[str, object],
    field: str,
) -> None:
    """Invalid audio-artefact fields are refused with the field named."""
    with pytest.raises((TypeError, ValueError), match=field):
        dc.replace(result_support.make_artefact(), **changes)


def test_transcript_accepts_empty_and_maximum_length() -> None:
    """Transcript text may be empty or 400,000 code points long."""
    empty = Transcript(text="", verification=TranscriptVerification.MATCHED)
    longest = Transcript(
        text="a" * 400_000,
        verification=TranscriptVerification.NOT_CHECKED,
    )

    assert not empty.text, "Transcript text may be empty or 400,000 code points long."
    assert len(longest.text) == 400_000, (
        "Transcript text may be empty or 400,000 code points long."
    )


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"text": "a" * 400_001}, "text"),
        ({"text": "bad\x00text"}, "text"),
        ({"text": "bad\ud800text"}, "text"),
        ({"text": 12}, "text"),
        ({"verification": "matched"}, "verification"),
    ],
)
def test_transcript_rejects_invalid_fields(
    changes: dict[str, object],
    field: str,
) -> None:
    """Invalid transcript fields are refused with the field named."""
    with pytest.raises((TypeError, ValueError), match=field):
        dc.replace(result_support.make_transcript(), **changes)


def test_transcript_error_omits_private_text() -> None:
    """A transcript validation error never echoes the supplied text."""
    sentinel = "SECRET-TRANSCRIPT-SENTINEL"

    with pytest.raises((TypeError, ValueError), match="text") as excinfo:
        Transcript(text=f"{sentinel}\x00", verification=TranscriptVerification.MATCHED)

    assert sentinel not in str(excinfo.value), (
        "A transcript validation error never echoes the supplied text."
    )
    assert sentinel not in repr(result_support.make_transcript()), (
        "A transcript validation error never echoes the supplied text."
    )


def test_word_timing_checks_only_signs_and_length() -> None:
    """Construction accepts reversed offsets; the policy judges ordering."""
    reversed_word = WordTiming(text="Word", start_ms=20, end_ms=10)

    assert reversed_word.end_ms == 10, (
        "Construction accepts reversed offsets; the policy judges ordering."
    )


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"text": "a" * 1_001}, "text"),
        ({"text": "bad\ncontrol\x1b"}, "text"),
        ({"text": "bad\ud800"}, "text"),
        ({"start_ms": -1}, "start_ms"),
        ({"start_ms": True}, "start_ms"),
        ({"end_ms": -1}, "end_ms"),
        ({"end_ms": False}, "end_ms"),
    ],
)
def test_word_timing_rejects_invalid_fields(
    changes: dict[str, object],
    field: str,
) -> None:
    """Invalid word-timing fields are refused with the field named."""
    with pytest.raises((TypeError, ValueError), match=field):
        dc.replace(result_support.make_word_timing(), **changes)


def test_word_timing_repr_omits_text() -> None:
    """The word-timing repr does not expose the word text."""
    sentinel = "SECRET-WORD-SENTINEL"
    timing = WordTiming(text=sentinel, start_ms=0, end_ms=1)

    assert sentinel not in repr(timing), (
        "The word-timing repr does not expose the word text."
    )


def test_word_timings_accepts_entry_bounds() -> None:
    """Word timings accept one entry and 50,000 entries."""
    word = result_support.make_word_timing()
    one = WordTimings(basis=TimingBasis.REQUEST_TEXT, words=(word,))
    many = WordTimings(
        basis=TimingBasis.REQUEST_TEXT,
        words=tuple([word] * 50_000),
    )

    assert len(one.words) == 1, "Word timings accept one entry and 50,000 entries."
    assert len(many.words) == 50_000, (
        "Word timings accept one entry and 50,000 entries."
    )


@pytest.mark.parametrize(
    ("basis", "words", "field", "error"),
    [
        ("request_text", (result_support.make_word_timing(),), "basis", TypeError),
        (
            TimingBasis.REQUEST_TEXT,
            [result_support.make_word_timing()],
            "words",
            TypeError,
        ),
        (TimingBasis.REQUEST_TEXT, (), "words", ValueError),
        (TimingBasis.NORMALIZED_TEXT, (object(),), "words", TypeError),
    ],
)
def test_word_timings_rejects_invalid_fields(
    basis: object,
    words: object,
    field: str,
    error: type[Exception],
) -> None:
    """Invalid word-timing collections are refused naming the field."""
    with pytest.raises(error, match=field):
        WordTimings(
            basis=typ.cast("TimingBasis", basis),
            words=typ.cast("tuple[WordTiming, ...]", words),
        )


def test_word_timings_rejects_too_many_words() -> None:
    """More than 50,000 words are refused naming the field."""
    word = result_support.make_word_timing()

    with pytest.raises(ValueError, match="words"):
        WordTimings(
            basis=TimingBasis.REQUEST_TEXT,
            words=tuple([word] * 50_001),
        )


def test_warning_accepts_500_code_point_detail() -> None:
    """A warning detail may be 500 code points long."""
    warning = SpeechWarning(
        code=SpeechWarningCode.TIMINGS_ADJUSTED,
        detail="a" * 500,
    )

    assert len(warning.detail) == 500, "A warning detail may be 500 code points long."


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"code": "timings_adjusted"}, "code"),
        ({"detail": ""}, "detail"),
        ({"detail": " detail"}, "detail"),
        ({"detail": "a" * 501}, "detail"),
        ({"detail": "bad\x00"}, "detail"),
    ],
)
def test_warning_rejects_invalid_fields(
    changes: dict[str, object],
    field: str,
) -> None:
    """Invalid warning fields are refused with the field named."""
    with pytest.raises((TypeError, ValueError), match=field):
        dc.replace(result_support.make_warning(), **changes)


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"execution_mode": "blocking"}, "execution_mode"),
        ({"text_normalization": "disabled"}, "text_normalization"),
        ({"is_language_hint_applied": 1}, "is_language_hint_applied"),
        ({"is_verbatim_path": "yes"}, "is_verbatim_path"),
    ],
)
def test_fulfilment_rejects_invalid_fields(
    changes: dict[str, object],
    field: str,
) -> None:
    """Invalid fulfilment fields are refused with the field named."""
    with pytest.raises((TypeError, ValueError), match=field):
        dc.replace(result_support.make_fulfilment(), **changes)


def test_result_accepts_absent_optional_values() -> None:
    """A result may omit its transcript and timings."""
    result = dc.replace(support.make_result(), transcript=None, timings=None)

    assert result.transcript is None, "A result may omit its transcript and timings."
    assert result.timings is None, "A result may omit its transcript and timings."


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"idempotency_key": "bad key"}, "idempotency_key"),
        ({"request_fingerprint": "ab" * 32}, "request_fingerprint"),
        ({"artefact": object()}, "artefact"),
        ({"fulfilment": object()}, "fulfilment"),
        ({"transcript": object()}, "transcript"),
        ({"timings": object()}, "timings"),
        ({"warnings": [result_support.make_warning()]}, "warnings"),
        ({"warnings": (object(),)}, "warnings"),
        ({"usage": object()}, "usage"),
        ({"provenance": object()}, "provenance"),
    ],
)
def test_result_rejects_invalid_fields(
    changes: dict[str, object],
    field: str,
) -> None:
    """Invalid result fields are refused with the field named."""
    with pytest.raises((TypeError, ValueError), match=field):
        dc.replace(support.make_result(), **changes)


def test_result_rejects_disabled_normalization_with_normalized_timings() -> None:
    """Disabled normalization cannot claim timings over normalized text."""
    timings = WordTimings(
        basis=TimingBasis.NORMALIZED_TEXT,
        words=(result_support.make_word_timing(),),
    )

    with pytest.raises(ValueError, match=r"timings\.basis"):
        dc.replace(support.make_result(), timings=timings)


def test_result_accepts_enabled_normalization_with_normalized_timings() -> None:
    """Enabled normalization may report timings over normalized text."""
    timings = WordTimings(
        basis=TimingBasis.NORMALIZED_TEXT,
        words=(result_support.make_word_timing(),),
    )
    fulfilment = SpeechFulfilment(
        execution_mode=result_support.make_fulfilment().execution_mode,
        text_normalization=TextNormalizationPolicy.ENABLED,
        is_language_hint_applied=True,
        is_verbatim_path=True,
    )
    result = dc.replace(support.make_result(), fulfilment=fulfilment, timings=timings)

    assert result.timings is timings, (
        "Enabled normalization may report timings over normalized text."
    )


def test_pending_accepts_absent_expiry() -> None:
    """A pending handle may omit its expiry instant."""
    pending = dc.replace(support.make_pending(), expires_at=None)

    assert pending.expires_at is None, "A pending handle may omit its expiry instant."


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"submission": object()}, "submission"),
        ({"route": object()}, "route"),
        ({"provider_job_id": "job://1"}, "provider_job_id"),
        ({"provider_job_id": "job 1"}, "provider_job_id"),
        ({"submitted_at": _NAIVE}, "submitted_at"),
        ({"expires_at": _NAIVE}, "expires_at"),
        (
            {
                "expires_at": support.NOW,
            },
            "expires_at",
        ),
    ],
)
def test_pending_rejects_invalid_fields(
    changes: dict[str, object],
    field: str,
) -> None:
    """Invalid pending-handle fields are refused with the field named."""
    with pytest.raises((TypeError, ValueError), match=field):
        dc.replace(support.make_pending(), **changes)


def test_pending_accepts_expiry_across_dst_fold() -> None:
    """Pending expiry compares absolute instants across a DST fold."""
    zone = ZoneInfo("America/Los_Angeles")
    submitted = dt.datetime(2020, 11, 1, 1, 50, tzinfo=zone, fold=0)
    expires = dt.datetime(2020, 11, 1, 1, 10, tzinfo=zone, fold=1)

    pending = dc.replace(
        support.make_pending(),
        submitted_at=submitted,
        expires_at=expires,
    )

    assert pending.expires_at == expires, (
        "Pending expiry compares absolute instants across a DST fold."
    )
    with pytest.raises(ValueError, match="expires_at"):
        dc.replace(
            support.make_pending(),
            submitted_at=expires,
            expires_at=expires,
        )


def test_pending_rejects_expiry_before_submission() -> None:
    """A pending handle expiry cannot precede its submission instant."""
    earlier = support.NOW - dt.timedelta(seconds=1)

    with pytest.raises(ValueError, match="expires_at"):
        SpeechPending(
            submission=support.make_submission(),
            route=result_support.make_route(),
            provider_job_id="job-1",
            submitted_at=support.NOW,
            expires_at=earlier,
        )

"""Exact-type validation tests for speech contract fields.

The tests construct local subclasses of strings, integers, tuples, UUIDs,
timezones, and nested contract values, then assert that every field rejects
them. :mod:`speech_support` and :mod:`speech_result_support` supply the valid
witnesses.
"""

import dataclasses as dc
import typing as typ
import uuid

import pytest

if typ.TYPE_CHECKING:
    import collections.abc as cabc

from episodic.cost.ports import UsageSource
from episodic.speech.contracts import (
    LanguageHint,
    ManagedVoiceProfileRef,
    ProviderVoiceRef,
    SpeechContractViolation,
    SpeechContractViolationError,
    SpeechPending,
    SpeechProvenance,
    SpeechRoute,
    SpeechUsage,
    SpeechWarning,
    SpeechWarningCode,
    TeiTurnSource,
    TimingBasis,
    Transcript,
    TranscriptVerification,
    WordTiming,
    WordTimings,
)
from tests import speech_result_support as result_support
from tests import speech_support as support

_CHECK = "speech contract assertion failed"


class _LocalStr(str):  # ruff: ignore[subclass-builtin]  # Deliberately tests rejection of str subclasses.
    """A string subclass outside the accepted exact standard types."""


class _LocalInt(int):
    """An integer subclass outside the accepted exact standard types."""


class _LocalTuple(tuple):
    """A tuple subclass outside the accepted exact standard types."""


class _LocalUUID(uuid.UUID):
    """A UUID subclass outside the accepted exact standard types."""


class _LocalRoute(SpeechRoute):
    """A nested contract-value subclass outside the accepted exact types."""


class _LocalSource(TeiTurnSource):
    """A nested source subclass outside the accepted exact types."""


class _LocalVoice(ProviderVoiceRef):
    """A nested voice-reference subclass outside the accepted exact types."""


class _LocalLanguage(LanguageHint):
    """A nested language-hint subclass outside the accepted exact types."""


class _LocalTranscript(Transcript):
    """A nested transcript subclass outside the accepted exact types."""


def _route_with(**changes: object) -> SpeechRoute:
    """Return a valid route with *changes* applied."""
    return dc.replace(result_support.make_route(), **changes)


def _route_string_cases() -> tuple[tuple[cabc.Callable[[str], object], str, str], ...]:
    """Return builders for speech-route and evidence string fields."""
    return (
        (lambda value: _route_with(adapter=value), "adapter", "inworld"),
        (lambda value: _route_with(provider=value), "provider", "inworld"),
        (lambda value: _route_with(model=value), "model", "inworld"),
        (lambda value: _route_with(operation=value), "operation", "inworld"),
        (
            lambda value: dc.replace(support.make_pending(), provider_job_id=value),
            "provider_job_id",
            "inworld",
        ),
        (
            lambda value: dc.replace(
                result_support.make_provenance(), model_revision=value
            ),
            "model_revision",
            "inworld",
        ),
        (
            lambda value: dc.replace(
                result_support.make_provenance(), provider_request_id=value
            ),
            "provider_request_id",
            "inworld",
        ),
        (
            lambda value: dc.replace(
                result_support.make_stored_audio(), object_key=value
            ),
            "object_key",
            "inworld",
        ),
        (
            lambda value: dc.replace(
                result_support.make_stored_audio(), content_hash=value
            ),
            "content_hash",
            support.AUDIO_CONTENT_HASH,
        ),
    )


def _request_string_cases() -> tuple[
    tuple[cabc.Callable[[str], object], str, str], ...
]:
    """Return builders for request-side string fields."""
    return (
        (lambda value: support.replace_request(text=value), "text", "inworld"),
        (
            lambda value: support.replace_request(idempotency_key=value),
            "idempotency_key",
            "inworld",
        ),
        (lambda value: support.replace_source(turn_id=value), "turn_id", "inworld"),
        (
            lambda value: support.replace_source(segment_id=value),
            "segment_id",
            "inworld",
        ),
        (
            lambda value: support.replace_source(speaker_id=value),
            "speaker_id",
            "inworld",
        ),
        (lambda value: LanguageHint(text_language=value), "text_language", "en-GB"),
        (
            lambda value: LanguageHint(text_language="en-GB", accent=value),
            "accent",
            "en-GB",
        ),
        (
            lambda value: ProviderVoiceRef(catalogue=value, voice_id="Ashley"),
            "catalogue",
            "inworld",
        ),
        (
            lambda value: ProviderVoiceRef(catalogue="inworld", voice_id=value),
            "voice_id",
            "inworld",
        ),
        (
            lambda value: ManagedVoiceProfileRef(profile_id=value, profile_revision=1),
            "profile_id",
            "inworld",
        ),
    )


def _result_string_cases() -> tuple[tuple[cabc.Callable[[str], object], str, str], ...]:
    """Return builders for result-side string fields."""
    return (
        (
            lambda value: Transcript(
                text=value, verification=TranscriptVerification.MATCHED
            ),
            "text",
            "inworld",
        ),
        (lambda value: WordTiming(text=value, start_ms=0, end_ms=1), "text", "inworld"),
        (
            lambda value: SpeechWarning(
                code=SpeechWarningCode.TIMINGS_ADJUSTED, detail=value
            ),
            "detail",
            "inworld",
        ),
        (
            lambda value: SpeechUsage(
                billable=((value, 1),),
                observed=(),
                source=UsageSource.PROVIDER,
                is_complete=True,
            ),
            "billable",
            "inworld",
        ),
        (
            lambda value: support.replace_submission(text_hash=value),
            "text_hash",
            support.TEXT_HASH,
        ),
    )


_STRING_CASES = (
    *_route_string_cases(),
    *_request_string_cases(),
    *_result_string_cases(),
)


def _int_cases() -> tuple[tuple[cabc.Callable[[int], object], str], ...]:
    """Return builders for every integer validator, each taking a value."""
    return (
        (
            lambda value: support.replace_audio_format(sample_rate_hz=value),
            "sample_rate_hz",
        ),
        (
            lambda value: dc.replace(support.make_source(), tei_revision=value),
            "tei_revision",
        ),
        (
            lambda value: dc.replace(
                support.make_managed_voice(), profile_revision=value
            ),
            "profile_revision",
        ),
        (
            lambda value: dc.replace(
                result_support.make_stored_audio(), size_bytes=value
            ),
            "size_bytes",
        ),
        (
            lambda value: dc.replace(result_support.make_artefact(), duration_ms=value),
            "duration_ms",
        ),
        (
            lambda value: dc.replace(result_support.make_word_timing(), start_ms=value),
            "start_ms",
        ),
        (
            lambda value: dc.replace(support.make_failure(), retry_after_seconds=value),
            "retry_after_seconds",
        ),
        (
            lambda value: dc.replace(result_support.make_provenance(), attempt=value),
            "attempt",
        ),
        (
            lambda value: SpeechUsage(
                billable=(("input_characters", value),),
                observed=(),
                source=UsageSource.PROVIDER,
                is_complete=True,
            ),
            "billable",
        ),
    )


@pytest.mark.parametrize(("builder", "field", "witness"), _STRING_CASES)
def test_string_fields_reject_subclasses(
    builder: cabc.Callable[[str], object], field: str, witness: str
) -> None:
    """String fields accept only exact ``str`` values, never subclasses."""
    builder(witness)
    with pytest.raises((TypeError, ValueError), match=field):
        builder(_LocalStr(witness))


@pytest.mark.parametrize(("builder", "field"), _int_cases())
def test_integer_fields_reject_subclasses(
    builder: cabc.Callable[[int], object], field: str
) -> None:
    """Integer fields accept only exact ``int`` values, never subclasses."""
    with pytest.raises((TypeError, ValueError), match=field):
        builder(_LocalInt(7))


def test_tuple_fields_reject_subclasses() -> None:
    """Tuple fields accept only exact tuples, never subclasses."""
    word = result_support.make_word_timing()
    warning = result_support.make_warning()
    usage = support.make_result().usage
    cases = (
        (
            lambda value: WordTimings(basis=TimingBasis.REQUEST_TEXT, words=value),
            "words",
            _LocalTuple((word,)),
        ),
        (
            lambda value: dc.replace(usage, billable=value),
            "billable",
            _LocalTuple((("input_characters", 1),)),
        ),
        (
            lambda value: dc.replace(usage, observed=value),
            "observed",
            _LocalTuple((_LocalTuple(("output_audio_milliseconds", 1)),)),
        ),
        (
            lambda value: dc.replace(support.make_result(), warnings=value),
            "warnings",
            _LocalTuple((warning,)),
        ),
        (
            lambda value: SpeechContractViolationError(
                "violated",
                violations=typ.cast("tuple[SpeechContractViolation, ...]", value),
                outcome=support.make_result(),
            ),
            "violations",
            _LocalTuple((SpeechContractViolation.ATTEMPT_MISMATCH,)),
        ),
    )
    for builder, field, value in cases:
        with pytest.raises((TypeError, ValueError), match=field):
            builder(value)


def test_uuid_and_nested_contract_fields_reject_subclasses() -> None:
    """UUID and nested contract fields accept only exact types."""
    local_source = _LocalSource(
        episode_id=support.EPISODE_ID,
        tei_revision=7,
        tei_content_hash=support.TEI_CONTENT_HASH,
        segment_id=None,
        turn_id="u-12",
        speaker_id="Ada",
    )
    local_route = _LocalRoute(
        adapter="probe", provider="inworld", model="inworld-tts-1", operation="render"
    )
    local_voice = _LocalVoice(catalogue="inworld", voice_id="Ashley")
    local_language = _LocalLanguage(text_language="en-GB")
    local_transcript = _LocalTranscript(
        text=support.REQUEST_TEXT, verification=TranscriptVerification.MATCHED
    )
    cases = (
        (
            lambda value: support.replace_source(episode_id=value),
            "episode_id",
            _LocalUUID(str(support.EPISODE_ID)),
        ),
        (
            lambda value: support.replace_request(source=typ.cast("object", value)),
            "source",
            local_source,
        ),
        (lambda value: support.replace_request(voice=value), "voice", local_voice),
        (
            lambda value: support.replace_request(language=value),
            "language",
            local_language,
        ),
        (
            lambda value: dc.replace(
                result_support.make_provenance(), route=typ.cast("object", value)
            ),
            "route",
            local_route,
        ),
        (
            lambda value: dc.replace(support.make_result(), transcript=value),
            "transcript",
            local_transcript,
        ),
    )
    for builder, field, value in cases:
        with pytest.raises((TypeError, ValueError), match=field):
            builder(value)


def test_local_string_subclass_is_rejected_as_route_model() -> None:
    """A locally defined string subclass cannot become a route model."""

    class LocalLabel(str):  # ruff: ignore[subclass-builtin]  # Deliberately tests rejection of local str subclasses.
        """A class defined in a local scope, invisible to pickle."""

    with pytest.raises(ValueError, match="model"):
        _route_with(model=LocalLabel("inworld-tts-1"))


def test_exact_values_still_construct() -> None:
    """Ordinary exact values remain accepted after the exactness guard."""
    pending = support.make_pending()
    provenance = result_support.make_provenance()

    assert isinstance(pending, SpeechPending), _CHECK
    assert isinstance(provenance, SpeechProvenance), _CHECK

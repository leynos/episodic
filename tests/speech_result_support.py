"""Builders for result-side speech contract values."""

import datetime as dt

from episodic.cost.ports import UsageSource
from episodic.speech.contracts import (
    AudioArtefact,
    AudioFormat,
    SpeechExecutionMode,
    SpeechFulfilment,
    SpeechProvenance,
    SpeechRoute,
    SpeechUsage,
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
from tests import speech_support as support

SUBMITTED_AT = dt.datetime(2026, 6, 24, 8, 30, tzinfo=dt.UTC)
COMPLETED_AT = SUBMITTED_AT + dt.timedelta(seconds=1)
DEFAULT_OBJECT_KEY = "speech/renders/owner/fingerprint/attempt-0"


def make_usage() -> SpeechUsage:
    """Return canonical provider-reported usage."""
    return SpeechUsage(
        billable=(("input_characters", 25),),
        observed=(("output_audio_milliseconds", 1000),),
        source=UsageSource.PROVIDER,
        is_complete=True,
    )


def make_route() -> SpeechRoute:
    """Return the canonical speech synthesis route."""
    return support.make_route()


def make_provenance() -> SpeechProvenance:
    """Return canonical provenance for the first attempt."""
    return SpeechProvenance(
        route=make_route(),
        model_revision="model-rev-1",
        attempt=0,
        provider_request_id="req-1",
        submitted_at=SUBMITTED_AT,
        completed_at=COMPLETED_AT,
    )


def make_stored_audio(object_key: str = DEFAULT_OBJECT_KEY) -> StoredAudio:
    """Return a stored-audio reference with canonical hash and size."""
    return StoredAudio(
        object_key=object_key,
        content_hash=support.AUDIO_CONTENT_HASH,
        size_bytes=128,
    )


def make_artefact(
    audio_format: AudioFormat | None = None,
    duration_ms: int = 1000,
) -> AudioArtefact:
    """Return an audio artefact with the canonical or supplied format."""
    selected = audio_format if audio_format is not None else support.make_audio_format()
    return AudioArtefact(
        stored=make_stored_audio(),
        audio_format=selected,
        duration_ms=duration_ms,
    )


def make_transcript() -> Transcript:
    """Return a matched transcript of the canonical request text."""
    return Transcript(
        text=support.REQUEST_TEXT,
        verification=TranscriptVerification.MATCHED,
    )


def make_word_timing(
    text: str = "Welcome",
    start_ms: int = 0,
    end_ms: int = 500,
) -> WordTiming:
    """Return one word timing."""
    return WordTiming(text=text, start_ms=start_ms, end_ms=end_ms)


def make_word_timings() -> WordTimings:
    """Return request-text timings with one word."""
    return WordTimings(
        basis=TimingBasis.REQUEST_TEXT,
        words=(make_word_timing(),),
    )


def make_warning() -> SpeechWarning:
    """Return a canonical speech warning."""
    return SpeechWarning(
        code=SpeechWarningCode.ACCENT_NOT_APPLIED,
        detail="accent omitted",
    )


def make_fulfilment() -> SpeechFulfilment:
    """Return a truthful fulfilment attestation for the canonical request."""
    return SpeechFulfilment(
        execution_mode=SpeechExecutionMode.BLOCKING,
        text_normalization=TextNormalizationPolicy.DISABLED,
        is_language_hint_applied=True,
        is_verbatim_path=True,
    )

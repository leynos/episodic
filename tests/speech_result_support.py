"""Builders for result-side speech contract values.

The builders create valid usage, route, provenance, timing, artefact, result,
and pending values so tests can focus on one field or invariant at a time.
:mod:`test_speech_results`, :mod:`test_speech_usage`,
:mod:`test_speech_timestamps`, :mod:`test_speech_exact_types`,
:mod:`test_speech_value_semantics`, :mod:`speech_conformance_cases`, and
:mod:`speech_conformance_mutations` import it.
"""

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
    """Return canonical provider-reported usage.

    Returns
    -------
    SpeechUsage
        Usage with one billable metric, one observed metric, the provider
        source, and complete reporting.
    """
    return SpeechUsage(
        billable=(("input_characters", 25),),
        observed=(("output_audio_milliseconds", 1000),),
        source=UsageSource.PROVIDER,
        is_complete=True,
    )


def make_route() -> SpeechRoute:
    """Return the canonical speech synthesis route.

    Returns
    -------
    SpeechRoute
        Route naming the probe adapter, inworld provider, inworld-tts-1 model,
        and render operation.
    """
    return support.make_route()


def make_provenance() -> SpeechProvenance:
    """Return canonical provenance for the first attempt.

    Returns
    -------
    SpeechProvenance
        Provenance with the canonical route, a pinned model revision, attempt
        zero, a provider request identifier, and submission and completion
        instants one second apart.
    """
    return SpeechProvenance(
        route=make_route(),
        model_revision="model-rev-1",
        attempt=0,
        provider_request_id="req-1",
        submitted_at=SUBMITTED_AT,
        completed_at=COMPLETED_AT,
    )


def make_stored_audio(object_key: str = DEFAULT_OBJECT_KEY) -> StoredAudio:
    """Return a stored-audio reference with canonical hash and size.

    Parameters
    ----------
    object_key : str
        Speech object key under which the bytes are stored.

    Returns
    -------
    StoredAudio
        Reference with the supplied key, canonical audio content hash, and
        size of 128 bytes.
    """
    return StoredAudio(
        object_key=object_key,
        content_hash=support.AUDIO_CONTENT_HASH,
        size_bytes=128,
    )


def make_artefact(
    audio_format: AudioFormat | None = None,
    duration_ms: int = 1000,
) -> AudioArtefact:
    """Return an audio artefact with the canonical or supplied format.

    Parameters
    ----------
    audio_format : AudioFormat | None
        Format of the stored audio; defaults to the canonical WAV format when
        ``None``.
    duration_ms : int
        Positive duration in milliseconds.

    Returns
    -------
    AudioArtefact
        Artefact pairing the canonical stored-audio reference with the selected
        format and duration.
    """
    selected = audio_format if audio_format is not None else support.make_audio_format()
    return AudioArtefact(
        stored=make_stored_audio(),
        audio_format=selected,
        duration_ms=duration_ms,
    )


def make_transcript() -> Transcript:
    """Return a matched transcript of the canonical request text.

    Returns
    -------
    Transcript
        Transcript carrying the canonical request text and a matched
        verification result.
    """
    return Transcript(
        text=support.REQUEST_TEXT,
        verification=TranscriptVerification.MATCHED,
    )


def make_word_timing(
    text: str = "Welcome",
    start_ms: int = 0,
    end_ms: int = 500,
) -> WordTiming:
    """Return one word timing.

    Parameters
    ----------
    text : str
        Word text.
    start_ms : int
        Start offset in milliseconds.
    end_ms : int
        End offset in milliseconds.

    Returns
    -------
    WordTiming
        Timing value with the supplied text and offsets.
    """
    return WordTiming(text=text, start_ms=start_ms, end_ms=end_ms)


def make_word_timings() -> WordTimings:
    """Return request-text timings with one word.

    Returns
    -------
    WordTimings
        Timings over request text containing the canonical single-word timing.
    """
    return WordTimings(
        basis=TimingBasis.REQUEST_TEXT,
        words=(make_word_timing(),),
    )


def make_warning() -> SpeechWarning:
    """Return a canonical speech warning.

    Returns
    -------
    SpeechWarning
        Warning with the accent-not-applied code and a short detail label.
    """
    return SpeechWarning(
        code=SpeechWarningCode.ACCENT_NOT_APPLIED,
        detail="accent omitted",
    )


def make_fulfilment() -> SpeechFulfilment:
    """Return a truthful fulfilment attestation for the canonical request.

    Returns
    -------
    SpeechFulfilment
        Blocking, disabled-normalization, language-hint-applied, verbatim-path
        attestation.
    """
    return SpeechFulfilment(
        execution_mode=SpeechExecutionMode.BLOCKING,
        text_normalization=TextNormalizationPolicy.DISABLED,
        is_language_hint_applied=True,
        is_verbatim_path=True,
    )

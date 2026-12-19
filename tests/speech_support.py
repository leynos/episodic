"""Builders for valid speech contract values used across the test suite.

Each builder returns a fully valid witness so a test can derive an invalid
case with ``dataclasses.replace`` or an alternative with explicit arguments.
"""

import dataclasses as dc
import datetime as dt
import typing as typ
import uuid

from episodic.cost.primitives import IdempotencyKey
from episodic.speech.contracts import (
    AudioCodec,
    AudioContainer,
    AudioFormat,
    FormatSubstitution,
    LanguageHint,
    ManagedVoiceProfileRef,
    OutputPreferences,
    ProviderVoiceRef,
    ReferenceAudioVoiceRef,
    SpeechExecutionMode,
    SpeechRequest,
    SpeechSubmission,
    TeiTurnSource,
    TextNormalizationPolicy,
    TimingRequirement,
    VerbatimRequirement,
    VoiceReference,
    speech_submission,
)

if typ.TYPE_CHECKING:
    import enum

EPISODE_ID = uuid.UUID("018f3a1c-7b2e-7c4d-9a51-3f2b6c1d0e9a")
TEI_CONTENT_HASH = "sha256:" + "ab" * 32
REQUEST_TEXT = "Welcome back to the show."
IDEMPOTENCY_KEY = IdempotencyKey("run:42:node:narration:turn:u-12")
NOW = dt.datetime(2026, 6, 24, 8, 30, tzinfo=dt.UTC)


def make_source() -> TeiTurnSource:
    """Return the canonical TEI turn source used by the example request."""
    return TeiTurnSource(
        episode_id=EPISODE_ID,
        tei_revision=7,
        tei_content_hash=TEI_CONTENT_HASH,
        segment_id=None,
        turn_id="u-12",
        speaker_id="Ada",
    )


def make_audio_format() -> AudioFormat:
    """Return the canonical 48 kHz mono WAV format."""
    return AudioFormat(
        container=AudioContainer.WAV,
        codec=AudioCodec.PCM_S16LE,
        sample_rate_hz=48_000,
        channel_count=1,
    )


def make_output() -> OutputPreferences:
    """Return the canonical output preferences."""
    return OutputPreferences(
        audio_format=make_audio_format(),
        substitution=FormatSubstitution.FORBIDDEN,
        word_timings=TimingRequirement.REQUIRED,
    )


def make_voice() -> ProviderVoiceRef:
    """Return the canonical provider voice reference."""
    return ProviderVoiceRef(catalogue="inworld", voice_id="Ashley")


def make_managed_voice(revision: int = 1) -> ManagedVoiceProfileRef:
    """Return a managed voice profile pinned to *revision*."""
    return ManagedVoiceProfileRef(profile_id="narrator", profile_revision=revision)


def make_language() -> LanguageHint:
    """Return the canonical British English language hint."""
    return LanguageHint(text_language="en-GB")


def make_request() -> SpeechRequest:
    """Return the canonical example request from the design."""
    return SpeechRequest(
        source=make_source(),
        text=REQUEST_TEXT,
        voice=make_voice(),
        language=make_language(),
        output=make_output(),
        execution_mode=SpeechExecutionMode.BLOCKING,
        text_normalization=TextNormalizationPolicy.DISABLED,
        verbatim=VerbatimRequirement.VERBATIM,
        idempotency_key=IDEMPOTENCY_KEY,
        attempt=0,
    )


def make_submission(request: SpeechRequest | None = None) -> SpeechSubmission:
    """Return the submission for *request*, or for the canonical request."""
    return speech_submission(request if request is not None else make_request())


def replace_request(**changes: object) -> SpeechRequest:
    """Return the canonical request with *changes* applied."""
    return dc.replace(make_request(), **changes)


def replace_source(**changes: object) -> TeiTurnSource:
    """Return the canonical source with *changes* applied."""
    return dc.replace(make_source(), **changes)


def replace_audio_format(**changes: object) -> AudioFormat:
    """Return the canonical audio format with *changes* applied."""
    return dc.replace(make_audio_format(), **changes)


def replace_submission(**changes: object) -> SpeechSubmission:
    """Return the canonical submission with *changes* applied."""
    return dc.replace(make_submission(), **changes)


def _cycle(enum_type: type[enum.Enum], current: enum.Enum) -> enum.Enum:
    """Return the next member of *enum_type* after *current*."""
    members = list(enum_type)
    index = members.index(current)
    return members[(index + 1) % len(members)]


def _variant_voice(voice: object) -> object:
    """Return a voice reference of a different kind."""
    match voice:
        case ProviderVoiceRef():
            return make_managed_voice(revision=1)
        case ManagedVoiceProfileRef() | ReferenceAudioVoiceRef():
            return ProviderVoiceRef(catalogue="inworld", voice_id="Ashley")
        case _:
            return ProviderVoiceRef(catalogue="inworld", voice_id="Ashley")


def _variant_language(language: LanguageHint | None) -> LanguageHint:
    """Return a language hint that differs from *language*."""
    if language is not None and language.text_language == "fr":
        return LanguageHint(text_language="en")
    return LanguageHint(text_language="fr")


def changed_request_variants(
    request: SpeechRequest,
) -> tuple[tuple[str, str, SpeechRequest], ...]:
    """Return one changed request per field with its digest effect.

    Returns
    -------
    tuple[tuple[str, str, SpeechRequest], ...]
        Triples of field name, effect (``both``, ``fp_only``, or ``neither``),
        and a request differing from *request* only in that field.
    """
    return (
        (
            "source",
            "fp_only",
            dc.replace(
                request,
                source=dc.replace(
                    request.source,
                    tei_revision=request.source.tei_revision + 1,
                ),
            ),
        ),
        ("text", "both", dc.replace(request, text=f"{request.text}x")),
        (
            "voice",
            "both",
            dc.replace(
                request,
                voice=typ.cast("VoiceReference", _variant_voice(request.voice)),
            ),
        ),
        (
            "output",
            "both",
            dc.replace(
                request,
                output=dc.replace(
                    request.output,
                    word_timings=typ.cast(
                        "TimingRequirement",
                        _cycle(TimingRequirement, request.output.word_timings),
                    ),
                ),
            ),
        ),
        (
            "execution_mode",
            "fp_only",
            dc.replace(
                request,
                execution_mode=typ.cast(
                    "SpeechExecutionMode",
                    _cycle(SpeechExecutionMode, request.execution_mode),
                ),
            ),
        ),
        (
            "text_normalization",
            "both",
            dc.replace(
                request,
                text_normalization=typ.cast(
                    "TextNormalizationPolicy",
                    _cycle(TextNormalizationPolicy, request.text_normalization),
                ),
            ),
        ),
        (
            "verbatim",
            "both",
            dc.replace(
                request,
                verbatim=typ.cast(
                    "VerbatimRequirement",
                    _cycle(VerbatimRequirement, request.verbatim),
                ),
            ),
        ),
        (
            "idempotency_key",
            "neither",
            dc.replace(
                request,
                idempotency_key=IdempotencyKey(f"{request.idempotency_key}-alt"),
            ),
        ),
        (
            "attempt",
            "neither",
            dc.replace(
                request,
                attempt=(request.attempt + 1) % 10_000,
            ),
        ),
        (
            "language",
            "both",
            dc.replace(
                request,
                language=_variant_language(request.language),
            ),
        ),
    )

"""Builders for valid speech contract values used across the test suite.

Each builder returns a fully valid witness so a test can derive an invalid
case with ``dataclasses.replace`` or an alternative with explicit arguments.
:mod:`speech_result_support` builds result-side values on top of these, and
the speech test modules, :mod:`speech_in_memory_adapter`,
:mod:`speech_port_contract_scenarios`, and :mod:`speech_probe_adapter` import
the builders.
"""

import dataclasses as dc
import datetime as dt
import typing as typ
import uuid

from episodic.cost.ports import UsageSource
from episodic.cost.primitives import IdempotencyKey
from episodic.speech.contracts import (
    AudioArtefact,
    AudioCodec,
    AudioContainer,
    AudioFormat,
    FormatSubstitution,
    LanguageHint,
    ManagedVoiceProfileRef,
    OutputPreferences,
    ProviderVoiceRef,
    ReferenceAudioVoiceRef,
    SpeechBillingState,
    SpeechExecutionMode,
    SpeechFailure,
    SpeechFailureCategory,
    SpeechFailureReason,
    SpeechFulfilment,
    SpeechPending,
    SpeechProvenance,
    SpeechRequest,
    SpeechResult,
    SpeechRoute,
    SpeechSubmission,
    SpeechUsage,
    StoredAudio,
    TeiTurnSource,
    TextNormalizationPolicy,
    TimingBasis,
    TimingRequirement,
    Transcript,
    TranscriptVerification,
    VerbatimRequirement,
    VoiceReference,
    WordTiming,
    WordTimings,
    speech_artefact_object_key,
    speech_request_fingerprint,
    speech_submission,
)

if typ.TYPE_CHECKING:
    import enum

EPISODE_ID = uuid.UUID("018f3a1c-7b2e-7c4d-9a51-3f2b6c1d0e9a")
TEI_CONTENT_HASH = "sha256:" + "ab" * 32
REQUEST_TEXT = "Welcome back to the show."
IDEMPOTENCY_KEY = IdempotencyKey("run:42:node:narration:turn:u-12")
NOW = dt.datetime(2026, 6, 24, 8, 30, tzinfo=dt.UTC)
AUDIO_CONTENT_HASH = "sha256:" + "cd" * 32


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


def make_changed_submission(**changes: object) -> SpeechSubmission:
    """Return the canonical submission with *changes* applied."""
    return dc.replace(make_submission(), **changes)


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


def _changed_source(request: SpeechRequest) -> SpeechRequest:
    """Return *request* with a newer TEI revision."""
    source = dc.replace(
        request.source,
        tei_revision=request.source.tei_revision + 1,
    )
    return dc.replace(request, source=source)


def _changed_voice(request: SpeechRequest) -> SpeechRequest:
    """Return *request* with a different voice reference."""
    voice = typ.cast("VoiceReference", _variant_voice(request.voice))
    return dc.replace(request, voice=voice)


def _changed_output(request: SpeechRequest) -> SpeechRequest:
    """Return *request* with different output preferences."""
    output = dc.replace(
        request.output,
        word_timings=typ.cast(
            "TimingRequirement",
            _cycle(TimingRequirement, request.output.word_timings),
        ),
    )
    return dc.replace(request, output=output)


def _changed_mode(request: SpeechRequest) -> SpeechRequest:
    """Return *request* with a different execution mode."""
    mode = typ.cast(
        "SpeechExecutionMode",
        _cycle(SpeechExecutionMode, request.execution_mode),
    )
    return dc.replace(request, execution_mode=mode)


def _changed_normalization(request: SpeechRequest) -> SpeechRequest:
    """Return *request* with a different normalization policy."""
    policy = typ.cast(
        "TextNormalizationPolicy",
        _cycle(TextNormalizationPolicy, request.text_normalization),
    )
    return dc.replace(request, text_normalization=policy)


def _changed_verbatim(request: SpeechRequest) -> SpeechRequest:
    """Return *request* with a different verbatim requirement."""
    verbatim = typ.cast(
        "VerbatimRequirement",
        _cycle(VerbatimRequirement, request.verbatim),
    )
    return dc.replace(request, verbatim=verbatim)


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
        ("source", "fp_only", _changed_source(request)),
        ("text", "both", dc.replace(request, text=f"{request.text}x")),
        ("voice", "both", _changed_voice(request)),
        ("output", "both", _changed_output(request)),
        ("execution_mode", "fp_only", _changed_mode(request)),
        ("text_normalization", "both", _changed_normalization(request)),
        ("verbatim", "both", _changed_verbatim(request)),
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
            dc.replace(request, attempt=(request.attempt + 1) % 10_000),
        ),
        (
            "language",
            "both",
            dc.replace(request, language=_variant_language(request.language)),
        ),
    )


def make_route() -> SpeechRoute:
    """Return the canonical speech synthesis route."""
    return SpeechRoute(
        adapter="probe",
        provider="inworld",
        model="inworld-tts-1",
        operation="render",
    )


def make_result(submission: SpeechSubmission | None = None) -> SpeechResult:
    """Return an honest, conformant result for *submission*."""
    submission = submission if submission is not None else make_submission()
    route = make_route()
    artefact = AudioArtefact(
        stored=StoredAudio(
            object_key=speech_artefact_object_key(submission),
            content_hash=AUDIO_CONTENT_HASH,
            size_bytes=128,
        ),
        audio_format=submission.output.audio_format,
        duration_ms=1000,
    )
    normalization = (
        TextNormalizationPolicy.DISABLED
        if submission.text_normalization is TextNormalizationPolicy.DISABLED
        else TextNormalizationPolicy.ENABLED
    )
    fulfilment = SpeechFulfilment(
        execution_mode=submission.execution_mode,
        text_normalization=normalization,
        is_language_hint_applied=True,
        is_verbatim_path=True,
    )
    transcript = None
    if submission.verbatim is VerbatimRequirement.VERBATIM_VERIFIED:
        transcript = Transcript(
            text=REQUEST_TEXT,
            verification=TranscriptVerification.MATCHED,
        )
    timings = None
    if submission.output.word_timings is not TimingRequirement.NONE:
        timings = WordTimings(
            basis=TimingBasis.REQUEST_TEXT,
            words=(WordTiming(text=REQUEST_TEXT, start_ms=0, end_ms=1000),),
        )
    usage = SpeechUsage(
        billable=(("input_characters", submission.text_characters),),
        observed=(("output_audio_milliseconds", 1000),),
        source=UsageSource.PROVIDER,
        is_complete=True,
    )
    provenance = SpeechProvenance(
        route=route,
        model_revision="model-rev-1",
        attempt=submission.attempt,
        provider_request_id="req-1",
        submitted_at=NOW,
        completed_at=NOW + dt.timedelta(seconds=1),
    )
    return SpeechResult(
        idempotency_key=submission.idempotency_key,
        request_fingerprint=speech_request_fingerprint(submission),
        artefact=artefact,
        fulfilment=fulfilment,
        transcript=transcript,
        timings=timings,
        warnings=(),
        usage=usage,
        provenance=provenance,
    )


def make_pending(submission: SpeechSubmission | None = None) -> SpeechPending:
    """Return a pending handle for *submission*."""
    submission = submission if submission is not None else make_submission()
    return SpeechPending(
        submission=submission,
        route=make_route(),
        provider_job_id="job-1",
        submitted_at=NOW,
        expires_at=NOW + dt.timedelta(hours=1),
    )


def make_failure(submission: SpeechSubmission | None = None) -> SpeechFailure:
    """Return a populated post-render failure for *submission*."""
    submission = submission if submission is not None else make_submission()
    return SpeechFailure(
        category=SpeechFailureCategory.POST_RENDER,
        reason=SpeechFailureReason.MALFORMED_RESPONSE,
        billing_state=SpeechBillingState.BILLED,
        idempotency_key=submission.idempotency_key,
        request_fingerprint=speech_request_fingerprint(submission),
        attempt=submission.attempt,
        route=make_route(),
    )

"""Mutation factories for the speech conformance metamorphic property.

Each factory changes one aspect of a valid submission or outcome while
preserving the rest, so the conformance policy can be checked against its
expected invariance or change. :mod:`test_speech_conformance`,
:mod:`test_speech_conformance_properties`, and :mod:`speech_conformance_cases`
import these factories.
"""

import collections.abc as cabc
import dataclasses as dc
import hashlib

from episodic.cost.primitives import IdempotencyKey
from episodic.speech.contracts import (
    AudioCodec,
    AudioContainer,
    AudioFormat,
    FormatSubstitution,
    SpeechContractViolation,
    SpeechDeviation,
    SpeechExecutionMode,
    SpeechOutcome,
    SpeechPending,
    SpeechSubmission,
    TextNormalizationPolicy,
    TimingBasis,
    TimingRequirement,
    Transcript,
    TranscriptVerification,
    VerbatimRequirement,
    WordTiming,
    WordTimings,
    speech_request_fingerprint,
)
from tests import speech_conformance_formats as formats
from tests import speech_result_support as result_support
from tests import speech_support as support

type MutationCase = tuple[SpeechSubmission, SpeechOutcome, SpeechPending | None]
type MutationFactory = cabc.Callable[[SpeechSubmission], MutationCase]

_WAV_FORMAT = AudioFormat(
    container=AudioContainer.WAV,
    codec=AudioCodec.PCM_S16LE,
    sample_rate_hz=48_000,
    channel_count=1,
)
_MP3_FORMAT = AudioFormat(
    container=AudioContainer.MP3,
    codec=AudioCodec.MP3,
    sample_rate_hz=48_000,
    channel_count=1,
)
_DRIFTED = Transcript(
    text=support.REQUEST_TEXT,
    verification=TranscriptVerification.DRIFTED,
)


def _with_output(submission: SpeechSubmission, **changes: object) -> SpeechSubmission:
    """Return *submission* with output preferences changed."""
    return dc.replace(
        submission,
        output=dc.replace(submission.output, **changes),
    )


def _different_format(requested: AudioFormat) -> AudioFormat:
    """Return a format whose container differs from *requested*."""
    if requested.container is AudioContainer.MP3:
        return _WAV_FORMAT
    return _MP3_FORMAT


def _resume_route_mismatch(base: SpeechSubmission) -> MutationCase:
    """Return a result resumed from a handle with a different route."""
    result = support.make_result(base)
    other_route = dc.replace(result_support.make_route(), provider="fal")
    handle = dc.replace(support.make_pending(base), route=other_route)
    return base, result, handle


def _submission_mismatch(base: SpeechSubmission) -> MutationCase:
    """Return a queued handle carrying a different submission."""
    submission = dc.replace(base, execution_mode=SpeechExecutionMode.QUEUED)
    other = dc.replace(submission, attempt=(submission.attempt + 1) % 10_000)
    return submission, support.make_pending(other), None


def _pending_not_permitted(base: SpeechSubmission) -> MutationCase:
    """Return a pending handle for a blocking submission."""
    submission = dc.replace(base, execution_mode=SpeechExecutionMode.BLOCKING)
    return submission, support.make_pending(submission), None


def _pending_not_permitted_streaming(base: SpeechSubmission) -> MutationCase:
    """Return a pending handle for a streaming submission."""
    submission = dc.replace(base, execution_mode=SpeechExecutionMode.STREAMING)
    return submission, support.make_pending(submission), None


def _idempotency_key_mismatch(base: SpeechSubmission) -> MutationCase:
    """Return a result echoing a different idempotency key."""
    alternate = f"run:{base.idempotency_key}"
    result = dc.replace(
        support.make_result(base),
        idempotency_key=IdempotencyKey(alternate),
    )
    return base, result, None


def _request_fingerprint_mismatch(base: SpeechSubmission) -> MutationCase:
    """Return a result echoing a different request fingerprint."""
    expected = speech_request_fingerprint(base)
    alternate = "sha256:" + hashlib.sha256(expected.encode("ascii")).hexdigest()
    result = dc.replace(support.make_result(base), request_fingerprint=alternate)
    return base, result, None


def _attempt_mismatch(base: SpeechSubmission) -> MutationCase:
    """Return a result naming a different attempt."""
    result = support.make_result(base)
    provenance = dc.replace(
        result.provenance,
        attempt=(base.attempt + 1) % 10_000,
    )
    return base, dc.replace(result, provenance=provenance), None


def _artefact_key_mismatch(base: SpeechSubmission) -> MutationCase:
    """Return a result stored under a different object key."""
    result = support.make_result(base)
    stored = dc.replace(
        result.artefact.stored,
        object_key="speech/renders/mutant/attempt-0",
    )
    artefact = dc.replace(result.artefact, stored=stored)
    return base, dc.replace(result, artefact=artefact), None


def _format_substitution_forbidden(base: SpeechSubmission) -> MutationCase:
    """Return a result with a format that differs from a forbidden request."""
    submission = _with_output(base, substitution=FormatSubstitution.FORBIDDEN)
    result = support.make_result(submission)
    artefact = dc.replace(
        result.artefact,
        audio_format=_different_format(submission.output.audio_format),
    )
    return submission, dc.replace(result, artefact=artefact), None


def _format_mismatch_case(
    base: SpeechSubmission,
    requested: AudioFormat,
    actual: AudioFormat,
    *,
    substitution: FormatSubstitution = FormatSubstitution.FORBIDDEN,
) -> MutationCase:
    """Return a substitution result differing in one format field."""
    submission = _with_output(
        base,
        audio_format=requested,
        substitution=substitution,
    )
    result = support.make_result(submission)
    artefact = dc.replace(result.artefact, audio_format=actual)
    return submission, dc.replace(result, artefact=artefact), None


def _container_mismatch(base: SpeechSubmission) -> MutationCase:
    """Return a forbidden result whose container differs from the request."""
    return _format_mismatch_case(base, *formats.CONTAINER_MISMATCH)


def _codec_mismatch(base: SpeechSubmission) -> MutationCase:
    """Return a forbidden result whose codec differs from the request."""
    return _format_mismatch_case(base, *formats.CODEC_MISMATCH)


def _sample_rate_mismatch(base: SpeechSubmission) -> MutationCase:
    """Return a forbidden result whose sample rate differs from the request."""
    return _format_mismatch_case(base, *formats.SAMPLE_RATE_MISMATCH)


def _channel_count_mismatch(base: SpeechSubmission) -> MutationCase:
    """Return a forbidden result whose channel count differs from the request."""
    return _format_mismatch_case(base, *formats.CHANNEL_COUNT_MISMATCH)


def _bit_rate_mismatch(base: SpeechSubmission) -> MutationCase:
    """Return a forbidden MP3 result whose bit rate differs from the request."""
    return _format_mismatch_case(base, *formats.BIT_RATE_MISMATCH)


def _text_normalization_not_honoured(base: SpeechSubmission) -> MutationCase:
    """Return a result that enabled normalization when disabled was requested."""
    submission = dc.replace(
        base,
        text_normalization=TextNormalizationPolicy.DISABLED,
    )
    result = support.make_result(submission)
    fulfilment = dc.replace(
        result.fulfilment,
        text_normalization=TextNormalizationPolicy.ENABLED,
    )
    return submission, dc.replace(result, fulfilment=fulfilment), None


def _word_timings_missing(base: SpeechSubmission) -> MutationCase:
    """Return a result without required word timings."""
    submission = _with_output(base, word_timings=TimingRequirement.REQUIRED)
    result = dc.replace(support.make_result(submission), timings=None)
    return submission, result, None


def _word_timings_mutation(
    base: SpeechSubmission,
    *words: WordTiming,
) -> MutationCase:
    """Return a required-timings result whose words are *words*."""
    submission = _with_output(base, word_timings=TimingRequirement.REQUIRED)
    result = support.make_result(submission)
    timings = WordTimings(basis=TimingBasis.REQUEST_TEXT, words=words)
    return submission, dc.replace(result, timings=timings), None


def _word_timings_out_of_range(base: SpeechSubmission) -> MutationCase:
    """Return a result whose last word ends past the duration tolerance."""
    return _word_timings_mutation(
        base, WordTiming(text="Word", start_ms=0, end_ms=1051)
    )


def _word_timings_reversed_offsets(base: SpeechSubmission) -> MutationCase:
    """Return a result whose word ends before it starts."""
    return _word_timings_mutation(base, WordTiming(text="Word", start_ms=20, end_ms=10))


def _word_timings_decreasing_starts(base: SpeechSubmission) -> MutationCase:
    """Return a result whose second word starts before the first."""
    return _word_timings_mutation(
        base,
        WordTiming(text="First", start_ms=100, end_ms=200),
        WordTiming(text="Second", start_ms=50, end_ms=150),
    )


def _verbatim_not_assured(base: SpeechSubmission) -> MutationCase:
    """Return a verbatim request result lacking a verbatim path or transcript."""
    submission = dc.replace(base, verbatim=VerbatimRequirement.VERBATIM)
    result = support.make_result(submission)
    fulfilment = dc.replace(result.fulfilment, is_verbatim_path=False)
    return submission, dc.replace(result, fulfilment=fulfilment), None


def _verified_transcript_missing(base: SpeechSubmission) -> MutationCase:
    """Return a verified-verbatim result with no transcript."""
    submission = dc.replace(
        base,
        verbatim=VerbatimRequirement.VERBATIM_VERIFIED,
    )
    result = dc.replace(support.make_result(submission), transcript=None)
    return submission, result, None


def _transcript_drifted(base: SpeechSubmission) -> MutationCase:
    """Return a verbatim result whose transcript drifted."""
    submission = dc.replace(base, verbatim=VerbatimRequirement.VERBATIM)
    result = dc.replace(support.make_result(submission), transcript=_DRIFTED)
    return submission, result, None


def _allowed_format_substitution(base: SpeechSubmission) -> MutationCase:
    """Return an allowed MP3 substitution for a WAV request."""
    return _format_mismatch_case(
        base,
        formats.WAV_MONO_48K,
        formats.MP3_MONO_48K,
        substitution=FormatSubstitution.ALLOWED,
    )


def _best_effort_drifted_transcript(base: SpeechSubmission) -> MutationCase:
    """Return a best-effort result whose transcript drifted."""
    submission = dc.replace(base, verbatim=VerbatimRequirement.BEST_EFFORT)
    result = dc.replace(support.make_result(submission), transcript=_DRIFTED)
    return submission, result, None


def _best_effort_non_verbatim_path(base: SpeechSubmission) -> MutationCase:
    """Return a best-effort result without a verbatim path or transcript."""
    submission = dc.replace(base, verbatim=VerbatimRequirement.BEST_EFFORT)
    result = support.make_result(submission)
    fulfilment = dc.replace(result.fulfilment, is_verbatim_path=False)
    return submission, dc.replace(result, fulfilment=fulfilment, transcript=None), None


type ExemptionMutation = tuple[
    str,
    MutationFactory,
    tuple[SpeechDeviation, ...],
]

EXEMPTION_MUTATIONS: tuple[ExemptionMutation, ...] = (
    (
        "allowed-substitution",
        _allowed_format_substitution,
        (SpeechDeviation.OUTPUT_FORMAT_SUBSTITUTED,),
    ),
    *(
        (
            f"allowed-{match}-substitution",
            factory,
            (SpeechDeviation.OUTPUT_FORMAT_SUBSTITUTED,),
        )
        for match, factory in formats.allowed_mismatch_factories()
    ),
    (
        "best-effort-drifted",
        _best_effort_drifted_transcript,
        (),
    ),
    (
        "best-effort-non-verbatim",
        _best_effort_non_verbatim_path,
        (),
    ),
)


MUTATIONS: tuple[tuple[SpeechContractViolation, MutationFactory], ...] = (
    (SpeechContractViolation.RESUME_ROUTE_MISMATCH, _resume_route_mismatch),
    (SpeechContractViolation.SUBMISSION_MISMATCH, _submission_mismatch),
    (SpeechContractViolation.PENDING_NOT_PERMITTED, _pending_not_permitted),
    (
        SpeechContractViolation.PENDING_NOT_PERMITTED,
        _pending_not_permitted_streaming,
    ),
    (
        SpeechContractViolation.IDEMPOTENCY_KEY_MISMATCH,
        _idempotency_key_mismatch,
    ),
    (
        SpeechContractViolation.REQUEST_FINGERPRINT_MISMATCH,
        _request_fingerprint_mismatch,
    ),
    (SpeechContractViolation.ATTEMPT_MISMATCH, _attempt_mismatch),
    (SpeechContractViolation.ARTEFACT_KEY_MISMATCH, _artefact_key_mismatch),
    (
        SpeechContractViolation.FORMAT_SUBSTITUTION_FORBIDDEN,
        _format_substitution_forbidden,
    ),
    (
        SpeechContractViolation.FORMAT_SUBSTITUTION_FORBIDDEN,
        _container_mismatch,
    ),
    (
        SpeechContractViolation.FORMAT_SUBSTITUTION_FORBIDDEN,
        _codec_mismatch,
    ),
    (
        SpeechContractViolation.FORMAT_SUBSTITUTION_FORBIDDEN,
        _sample_rate_mismatch,
    ),
    (
        SpeechContractViolation.FORMAT_SUBSTITUTION_FORBIDDEN,
        _channel_count_mismatch,
    ),
    (
        SpeechContractViolation.FORMAT_SUBSTITUTION_FORBIDDEN,
        _bit_rate_mismatch,
    ),
    (
        SpeechContractViolation.TEXT_NORMALIZATION_NOT_HONOURED,
        _text_normalization_not_honoured,
    ),
    (SpeechContractViolation.WORD_TIMINGS_MISSING, _word_timings_missing),
    (
        SpeechContractViolation.WORD_TIMINGS_OUT_OF_RANGE,
        _word_timings_out_of_range,
    ),
    (
        SpeechContractViolation.WORD_TIMINGS_OUT_OF_RANGE,
        _word_timings_reversed_offsets,
    ),
    (
        SpeechContractViolation.WORD_TIMINGS_OUT_OF_RANGE,
        _word_timings_decreasing_starts,
    ),
    (SpeechContractViolation.VERBATIM_NOT_ASSURED, _verbatim_not_assured),
    (
        SpeechContractViolation.VERIFIED_TRANSCRIPT_MISSING,
        _verified_transcript_missing,
    ),
    (SpeechContractViolation.TRANSCRIPT_DRIFTED, _transcript_drifted),
)

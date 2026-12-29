"""Violation and deviation truth-table cases for the speech conformance policy.

Each case pairs a :class:`SpeechContractViolation` or :class:`SpeechDeviation`
with the submission and outcome that must trigger it. :mod:`test_speech_conformance`
and :mod:`test_speech_rule_coverage` import this table to check every policy
rule and to prove that each submission field maps to its rules.
"""

import dataclasses as dc

from episodic.cost.ports import UsageSource
from episodic.cost.primitives import IdempotencyKey
from episodic.speech.contracts import (
    SpeechContractViolation,
    SpeechDeviation,
    SpeechExecutionMode,
    SpeechOutcome,
    SpeechPending,
    SpeechResult,
    SpeechSubmission,
    TextNormalizationPolicy,
    TimingBasis,
    TimingRequirement,
    Transcript,
    TranscriptVerification,
    VerbatimRequirement,
    WordTiming,
    WordTimings,
)
from tests import speech_conformance_formats as formats
from tests import speech_result_support as result_support
from tests import speech_support as support

type ViolationCase = tuple[
    SpeechContractViolation,
    SpeechSubmission,
    SpeechOutcome,
    SpeechPending | None,
]
type DeviationCase = tuple[SpeechDeviation, SpeechSubmission, SpeechResult]


def _submission(**changes: object) -> SpeechSubmission:
    """Return the canonical submission with *changes* applied."""
    return support.make_changed_submission(**changes)


def _result(submission: SpeechSubmission | None = None) -> SpeechResult:
    """Return an honest result for *submission* or the canonical one."""
    return support.make_result(submission)


def _pending_violation_cases() -> list[ViolationCase]:
    """Return the four pending-outcome violation cases."""
    queued = _submission(execution_mode=SpeechExecutionMode.QUEUED)
    pending_for_other = support.make_pending(dc.replace(queued, attempt=1))
    other_route = dc.replace(result_support.make_route(), provider="fal")
    wrong_route_handle = dc.replace(support.make_pending(), route=other_route)
    streaming = _submission(execution_mode=SpeechExecutionMode.STREAMING)
    return [
        (
            SpeechContractViolation.RESUME_ROUTE_MISMATCH,
            _submission(),
            _result(),
            wrong_route_handle,
        ),
        (
            SpeechContractViolation.SUBMISSION_MISMATCH,
            queued,
            pending_for_other,
            None,
        ),
        (
            SpeechContractViolation.PENDING_NOT_PERMITTED,
            _submission(),
            support.make_pending(),
            None,
        ),
        (
            SpeechContractViolation.PENDING_NOT_PERMITTED,
            streaming,
            support.make_pending(streaming),
            None,
        ),
    ]


def _identity_violation_cases() -> list[ViolationCase]:
    """Return cases that mutate the echoed logical-call identity."""
    base = _result()
    return [
        (
            SpeechContractViolation.IDEMPOTENCY_KEY_MISMATCH,
            _submission(),
            dc.replace(base, idempotency_key=IdempotencyKey("run:other")),
            None,
        ),
        (
            SpeechContractViolation.REQUEST_FINGERPRINT_MISMATCH,
            _submission(),
            dc.replace(base, request_fingerprint=support.TEI_CONTENT_HASH),
            None,
        ),
        (
            SpeechContractViolation.ATTEMPT_MISMATCH,
            _submission(),
            dc.replace(
                base,
                provenance=dc.replace(base.provenance, attempt=1),
            ),
            None,
        ),
    ]


def _artefact_violation_cases() -> list[ViolationCase]:
    """Return cases that mutate the stored artefact evidence."""
    base = _result()
    wrong_object = dc.replace(
        base.artefact.stored,
        object_key="speech/renders/other/attempt-0",
    )
    return [
        (
            SpeechContractViolation.ARTEFACT_KEY_MISMATCH,
            _submission(),
            dc.replace(
                base,
                artefact=dc.replace(base.artefact, stored=wrong_object),
            ),
            None,
        ),
        (
            SpeechContractViolation.FORMAT_SUBSTITUTION_FORBIDDEN,
            _submission(),
            dc.replace(
                base,
                artefact=dc.replace(base.artefact, audio_format=formats.MP3_MONO_48K),
            ),
            None,
        ),
        *(
            (
                SpeechContractViolation.FORMAT_SUBSTITUTION_FORBIDDEN,
                *formats.forbidden_format_pair(requested, actual),
                None,
            )
            for requested, actual in formats.FORMAT_MISMATCHES
        ),
    ]


def _fulfilment_violation_cases() -> list[ViolationCase]:
    """Return cases that mutate normalization and verbatim attestations."""
    base = _result()
    return [
        (
            SpeechContractViolation.TEXT_NORMALIZATION_NOT_HONOURED,
            _submission(),
            dc.replace(
                base,
                fulfilment=dc.replace(
                    base.fulfilment,
                    text_normalization=TextNormalizationPolicy.ENABLED,
                ),
            ),
            None,
        ),
        (
            SpeechContractViolation.VERBATIM_NOT_ASSURED,
            _submission(),
            dc.replace(
                base,
                fulfilment=dc.replace(
                    base.fulfilment,
                    is_verbatim_path=False,
                ),
            ),
            None,
        ),
    ]


def _timing_violation_cases() -> list[ViolationCase]:
    """Return cases that mutate word-timing evidence."""
    base = _result()
    out_of_range = WordTimings(
        basis=TimingBasis.REQUEST_TEXT,
        words=(WordTiming(text="Word", start_ms=0, end_ms=1051),),
    )
    reversed_offsets = WordTimings(
        basis=TimingBasis.REQUEST_TEXT,
        words=(WordTiming(text="Word", start_ms=20, end_ms=10),),
    )
    decreasing_starts = WordTimings(
        basis=TimingBasis.REQUEST_TEXT,
        words=(
            WordTiming(text="First", start_ms=100, end_ms=200),
            WordTiming(text="Second", start_ms=50, end_ms=150),
        ),
    )
    return [
        (
            SpeechContractViolation.WORD_TIMINGS_MISSING,
            _submission(),
            dc.replace(base, timings=None),
            None,
        ),
        (
            SpeechContractViolation.WORD_TIMINGS_OUT_OF_RANGE,
            _submission(),
            dc.replace(base, timings=out_of_range),
            None,
        ),
        (
            SpeechContractViolation.WORD_TIMINGS_OUT_OF_RANGE,
            _submission(),
            dc.replace(base, timings=reversed_offsets),
            None,
        ),
        (
            SpeechContractViolation.WORD_TIMINGS_OUT_OF_RANGE,
            _submission(),
            dc.replace(base, timings=decreasing_starts),
            None,
        ),
    ]


def _transcript_violation_cases() -> list[ViolationCase]:
    """Return cases that mutate transcript evidence."""
    base = _result()
    verified = _submission(verbatim=VerbatimRequirement.VERBATIM_VERIFIED)
    verified_result = dc.replace(_result(verified), transcript=None)
    drifted = Transcript(
        text=support.REQUEST_TEXT,
        verification=TranscriptVerification.DRIFTED,
    )
    return [
        (
            SpeechContractViolation.VERIFIED_TRANSCRIPT_MISSING,
            verified,
            verified_result,
            None,
        ),
        (
            SpeechContractViolation.TRANSCRIPT_DRIFTED,
            _submission(),
            dc.replace(base, transcript=drifted),
            None,
        ),
    ]


def violation_cases() -> list[ViolationCase]:
    """Return one case per violation code with a conformant base."""
    return [
        *_pending_violation_cases(),
        *_identity_violation_cases(),
        *_artefact_violation_cases(),
        *_fulfilment_violation_cases(),
        *_timing_violation_cases(),
        *_transcript_violation_cases(),
    ]


def clean_submission() -> SpeechSubmission:
    """Return a submission whose honest result has no deviations."""
    return _submission(voice=support.make_managed_voice())


def _fulfilment_deviation_cases(
    clean: SpeechSubmission,
) -> list[DeviationCase]:
    """Return deviation cases that mutate fulfilment attestations."""
    result = _result(clean)
    return [
        (
            SpeechDeviation.LANGUAGE_HINT_NOT_APPLIED,
            clean,
            dc.replace(
                result,
                fulfilment=dc.replace(
                    result.fulfilment,
                    is_language_hint_applied=False,
                ),
            ),
        ),
        (
            SpeechDeviation.EXECUTION_MODE_SUBSTITUTED,
            clean,
            dc.replace(
                result,
                fulfilment=dc.replace(
                    result.fulfilment,
                    execution_mode=SpeechExecutionMode.STREAMING,
                ),
            ),
        ),
    ]


def _output_deviation_cases(clean: SpeechSubmission) -> list[DeviationCase]:
    """Return deviation cases that mutate output evidence."""
    result = _result(clean)
    preferred = dc.replace(
        clean,
        output=dc.replace(clean.output, word_timings=TimingRequirement.PREFERRED),
    )
    normalized = dc.replace(
        clean,
        text_normalization=TextNormalizationPolicy.ENABLED,
    )
    normalized_timings = WordTimings(
        basis=TimingBasis.NORMALIZED_TEXT,
        words=(result_support.make_word_timing(),),
    )
    return [
        (
            SpeechDeviation.OUTPUT_FORMAT_SUBSTITUTED,
            clean,
            dc.replace(
                result,
                artefact=dc.replace(result.artefact, audio_format=formats.MP3_MONO_48K),
            ),
        ),
        *(
            (
                SpeechDeviation.OUTPUT_FORMAT_SUBSTITUTED,
                *formats.allowed_format_pair(clean, requested, actual),
            )
            for requested, actual in formats.FORMAT_MISMATCHES
        ),
        (
            SpeechDeviation.WORD_TIMINGS_UNAVAILABLE,
            preferred,
            dc.replace(_result(preferred), timings=None),
        ),
        (
            SpeechDeviation.TIMINGS_REFER_TO_NORMALIZED_TEXT,
            normalized,
            dc.replace(_result(normalized), timings=normalized_timings),
        ),
    ]


def _usage_deviation_cases(clean: SpeechSubmission) -> list[DeviationCase]:
    """Return deviation cases that mutate usage and provenance evidence."""
    result = _result(clean)
    return [
        (
            SpeechDeviation.USAGE_ESTIMATED,
            clean,
            dc.replace(
                result,
                usage=dc.replace(result.usage, source=UsageSource.ESTIMATED),
            ),
        ),
        (
            SpeechDeviation.RENDER_NOT_PINNED,
            clean,
            dc.replace(
                result,
                provenance=dc.replace(result.provenance, model_revision=None),
            ),
        ),
    ]


def _provider_voice_deviation_case(clean: SpeechSubmission) -> DeviationCase:
    """Return the unpinned deviation for a provider voice reference."""
    provider_voice = dc.replace(clean, voice=support.make_voice())
    return (
        SpeechDeviation.RENDER_NOT_PINNED,
        provider_voice,
        _result(provider_voice),
    )


def deviation_cases() -> list[DeviationCase]:
    """Return one case per deviation, with a zero-deviation witness."""
    clean = clean_submission()
    return [
        *_fulfilment_deviation_cases(clean),
        *_output_deviation_cases(clean),
        *_usage_deviation_cases(clean),
        _provider_voice_deviation_case(clean),
    ]

"""One check function per speech contract violation rule.

Each private predicate receives a :class:`_ViolationContext` and returns
whether the outcome violates its submission. The ordered ``VIOLATION_CHECKS``
table pairs every :class:`SpeechContractViolation` member with its predicate
and is consumed by ``speech_outcome_violations`` in
:mod:`episodic.speech.contracts.conformance`, which evaluates the table in enum
order. Tests import the same table to prove every violation rule is covered.
"""

import collections.abc as cabc
import typing as typ

from episodic.speech.contracts import digests
from episodic.speech.contracts._conformance_enums import SpeechContractViolation
from episodic.speech.contracts._conformance_helpers import (
    _format_matches,
    _outcome_parts,
    _result_of,
    _route_of,
    _ViolationContext,
)
from episodic.speech.contracts.requests import (
    FormatSubstitution,
    SpeechExecutionMode,
    TextNormalizationPolicy,
    TimingRequirement,
    VerbatimRequirement,
)
from episodic.speech.contracts.timings import Transcript, TranscriptVerification

if typ.TYPE_CHECKING:
    from episodic.speech.contracts.results import SpeechResult

type _ViolationCheck = cabc.Callable[[_ViolationContext], bool]


def _resume_route_mismatch(case: _ViolationContext) -> bool:
    """Return whether a resumed outcome used a different route."""
    if case.resumed_from is None:
        return False
    route = _route_of(case.outcome)
    return route is not None and route != case.resumed_from.route


def _submission_mismatch(case: _ViolationContext) -> bool:
    """Return whether a pending handle carries a different submission."""
    pending = _outcome_parts(case.outcome)[1]
    return pending is not None and pending.submission != case.submission


def _pending_not_permitted(case: _ViolationContext) -> bool:
    """Return whether a pending handle answers a synchronous mode."""
    pending = _outcome_parts(case.outcome)[1]
    if pending is None:
        return False
    return case.submission.execution_mode in {
        SpeechExecutionMode.BLOCKING,
        SpeechExecutionMode.STREAMING,
    }


def _idempotency_key_mismatch(case: _ViolationContext) -> bool:
    """Return whether a result echoes a different idempotency key."""
    result = _result_of(case.outcome)
    return (
        result is not None and result.idempotency_key != case.submission.idempotency_key
    )


def _request_fingerprint_mismatch(case: _ViolationContext) -> bool:
    """Return whether a result echoes a different request fingerprint."""
    result = _result_of(case.outcome)
    if result is None:
        return False
    return result.request_fingerprint != digests.speech_request_fingerprint(
        case.submission
    )


def _attempt_mismatch(case: _ViolationContext) -> bool:
    """Return whether a result provenance names a different attempt."""
    result = _result_of(case.outcome)
    return result is not None and result.provenance.attempt != case.submission.attempt


def _artefact_key_mismatch(case: _ViolationContext) -> bool:
    """Return whether a result stores audio under a different object key."""
    result = _result_of(case.outcome)
    if result is None:
        return False
    expected = digests.speech_artefact_object_key(case.submission)
    return result.artefact.stored.object_key != expected


def _format_substitution_forbidden(case: _ViolationContext) -> bool:
    """Return whether forbidden format substitution occurred."""
    if case.submission.output.substitution is not FormatSubstitution.FORBIDDEN:
        return False
    result = _result_of(case.outcome)
    if result is None:
        return False
    return not _format_matches(
        case.submission.output.audio_format,
        result.artefact.audio_format,
    )


def _text_normalization_not_honoured(case: _ViolationContext) -> bool:
    """Return whether an explicit normalization policy was not honoured."""
    if case.submission.text_normalization is TextNormalizationPolicy.AUTOMATIC:
        return False
    result = _result_of(case.outcome)
    if result is None:
        return False
    return result.fulfilment.text_normalization != case.submission.text_normalization


def _word_timings_missing(case: _ViolationContext) -> bool:
    """Return whether required word timings are absent."""
    if case.submission.output.word_timings is not TimingRequirement.REQUIRED:
        return False
    result = _result_of(case.outcome)
    return result is not None and result.timings is None


def _word_timings_out_of_range(case: _ViolationContext) -> bool:
    """Return whether word timings are unordered or exceed the duration."""
    result = _result_of(case.outcome)
    if result is None or result.timings is None:
        return False
    limit = result.artefact.duration_ms + 50
    previous_start: int | None = None
    for word in result.timings.words:
        if word.end_ms < word.start_ms:
            return True
        if previous_start is not None and word.start_ms < previous_start:
            return True
        if word.end_ms > limit:
            return True
        previous_start = word.start_ms
    return False


def _non_best_effort_result(case: _ViolationContext) -> SpeechResult | None:
    """Return the result for a non-best-effort verbatim requirement."""
    if case.submission.verbatim is VerbatimRequirement.BEST_EFFORT:
        return None
    return _result_of(case.outcome)


def _verbatim_not_assured(case: _ViolationContext) -> bool:
    """Return whether non-best-effort speech lacks verbatim assurance."""
    result = _non_best_effort_result(case)
    if result is None:
        return False
    if result.fulfilment.is_verbatim_path:
        return False
    transcript = result.transcript
    return (
        transcript is None
        or transcript.verification is not TranscriptVerification.MATCHED
    )


def _verified_transcript_missing(case: _ViolationContext) -> bool:
    """Return whether verified verbatim speech lacks a checked transcript."""
    if case.submission.verbatim is not VerbatimRequirement.VERBATIM_VERIFIED:
        return False
    result = _result_of(case.outcome)
    if result is None:
        return False
    transcript = result.transcript
    return (
        transcript is None
        or transcript.verification is TranscriptVerification.NOT_CHECKED
    )


def _transcript_drifted(case: _ViolationContext) -> bool:
    """Return whether a verbatim request has a drifted transcript."""
    result = _non_best_effort_result(case)
    return result is not None and _has_drifted_transcript(result.transcript)


def _has_drifted_transcript(transcript: Transcript | None) -> bool:
    """Return whether *transcript* is present and drifted."""
    return (
        transcript is not None
        and transcript.verification is TranscriptVerification.DRIFTED
    )


VIOLATION_CHECKS: tuple[tuple[SpeechContractViolation, _ViolationCheck], ...] = (
    (SpeechContractViolation.RESUME_ROUTE_MISMATCH, _resume_route_mismatch),
    (SpeechContractViolation.SUBMISSION_MISMATCH, _submission_mismatch),
    (SpeechContractViolation.PENDING_NOT_PERMITTED, _pending_not_permitted),
    (SpeechContractViolation.IDEMPOTENCY_KEY_MISMATCH, _idempotency_key_mismatch),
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
        SpeechContractViolation.TEXT_NORMALIZATION_NOT_HONOURED,
        _text_normalization_not_honoured,
    ),
    (SpeechContractViolation.WORD_TIMINGS_MISSING, _word_timings_missing),
    (
        SpeechContractViolation.WORD_TIMINGS_OUT_OF_RANGE,
        _word_timings_out_of_range,
    ),
    (SpeechContractViolation.VERBATIM_NOT_ASSURED, _verbatim_not_assured),
    (
        SpeechContractViolation.VERIFIED_TRANSCRIPT_MISSING,
        _verified_transcript_missing,
    ),
    (SpeechContractViolation.TRANSCRIPT_DRIFTED, _transcript_drifted),
)

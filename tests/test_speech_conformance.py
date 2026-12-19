"""Truth-table tests for the speech conformance policy."""

import dataclasses as dc

import pytest

from episodic.cost.ports import UsageSource
from episodic.cost.primitives import IdempotencyKey
from episodic.speech.contracts import (
    AudioCodec,
    AudioContainer,
    AudioFormat,
    SpeechContractViolation,
    SpeechContractViolationError,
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
    require_conformant_outcome,
    speech_outcome_violations,
    speech_result_deviations,
)
from tests import speech_result_support as result_support
from tests import speech_support as support

_MP3_FORMAT = AudioFormat(
    container=AudioContainer.MP3,
    codec=AudioCodec.MP3,
    sample_rate_hz=48_000,
    channel_count=1,
)


def _submission(**changes: object) -> SpeechSubmission:
    """Return the canonical submission with *changes* applied."""
    return dc.replace(support.make_submission(), **changes)


def _result(submission: SpeechSubmission | None = None) -> SpeechResult:
    """Return an honest result for *submission* or the canonical one."""
    return support.make_result(submission)


type _ViolationCase = tuple[
    SpeechContractViolation,
    SpeechSubmission,
    SpeechOutcome,
    SpeechPending | None,
]


def _pending_violation_cases() -> list[_ViolationCase]:
    """Return the three pending-outcome violation cases."""
    queued = _submission(execution_mode=SpeechExecutionMode.QUEUED)
    pending_for_other = support.make_pending(dc.replace(queued, attempt=1))
    other_route = dc.replace(result_support.make_route(), provider="fal")
    wrong_route_handle = dc.replace(support.make_pending(), route=other_route)
    base_result = _result()
    return [
        (
            SpeechContractViolation.RESUME_ROUTE_MISMATCH,
            _submission(),
            base_result,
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
    ]


def _result_violation_cases() -> list[_ViolationCase]:
    """Return the eleven result-outcome violation cases."""
    base_result = _result()
    verified = _submission(verbatim=VerbatimRequirement.VERBATIM_VERIFIED)
    verified_result = dc.replace(_result(verified), transcript=None)
    drifted = Transcript(
        text=support.REQUEST_TEXT,
        verification=TranscriptVerification.DRIFTED,
    )
    out_of_range = WordTimings(
        basis=TimingBasis.REQUEST_TEXT,
        words=(WordTiming(text="Word", start_ms=0, end_ms=1051),),
    )
    wrong_object = dc.replace(
        base_result.artefact.stored,
        object_key="speech/renders/other/attempt-0",
    )
    return [
        (
            SpeechContractViolation.IDEMPOTENCY_KEY_MISMATCH,
            _submission(),
            dc.replace(base_result, idempotency_key=IdempotencyKey("run:other")),
            None,
        ),
        (
            SpeechContractViolation.REQUEST_FINGERPRINT_MISMATCH,
            _submission(),
            dc.replace(base_result, request_fingerprint=support.TEI_CONTENT_HASH),
            None,
        ),
        (
            SpeechContractViolation.ATTEMPT_MISMATCH,
            _submission(),
            dc.replace(
                base_result,
                provenance=dc.replace(base_result.provenance, attempt=1),
            ),
            None,
        ),
        (
            SpeechContractViolation.ARTEFACT_KEY_MISMATCH,
            _submission(),
            dc.replace(
                base_result,
                artefact=dc.replace(base_result.artefact, stored=wrong_object),
            ),
            None,
        ),
        (
            SpeechContractViolation.FORMAT_SUBSTITUTION_FORBIDDEN,
            _submission(),
            dc.replace(
                base_result,
                artefact=dc.replace(base_result.artefact, audio_format=_MP3_FORMAT),
            ),
            None,
        ),
        (
            SpeechContractViolation.TEXT_NORMALIZATION_NOT_HONOURED,
            _submission(),
            dc.replace(
                base_result,
                fulfilment=dc.replace(
                    base_result.fulfilment,
                    text_normalization=TextNormalizationPolicy.ENABLED,
                ),
            ),
            None,
        ),
        (
            SpeechContractViolation.WORD_TIMINGS_MISSING,
            _submission(),
            dc.replace(base_result, timings=None),
            None,
        ),
        (
            SpeechContractViolation.WORD_TIMINGS_OUT_OF_RANGE,
            _submission(),
            dc.replace(base_result, timings=out_of_range),
            None,
        ),
        (
            SpeechContractViolation.VERBATIM_NOT_ASSURED,
            _submission(),
            dc.replace(
                base_result,
                fulfilment=dc.replace(
                    base_result.fulfilment,
                    is_verbatim_path=False,
                ),
            ),
            None,
        ),
        (
            SpeechContractViolation.VERIFIED_TRANSCRIPT_MISSING,
            verified,
            verified_result,
            None,
        ),
        (
            SpeechContractViolation.TRANSCRIPT_DRIFTED,
            _submission(),
            dc.replace(base_result, transcript=drifted),
            None,
        ),
    ]


def _violation_cases() -> list[_ViolationCase]:
    """Return one case per violation code with a conformant base."""
    return [*_pending_violation_cases(), *_result_violation_cases()]


def test_violation_truth_table_is_exact_and_complete() -> None:
    """Each mutation triggers exactly its code and every code has a row."""
    cases = _violation_cases()
    covered = set()

    assert not speech_outcome_violations(_submission(), _result()), (
        "Each mutation triggers exactly its code and every code has a row."
    )
    for expected, submission, outcome, resumed_from in cases:
        actual = speech_outcome_violations(
            submission,
            outcome,
            resumed_from=resumed_from,
        )
        assert actual == (expected,), f"Expected only {expected} but got {actual}."
        covered.add(expected)
    assert covered == set(SpeechContractViolation), (
        "Each mutation triggers exactly its code and every code has a row."
    )


def _clean_submission() -> SpeechSubmission:
    """Return a submission whose honest result has no deviations."""
    return _submission(voice=support.make_managed_voice())


def _deviation_cases() -> list[tuple[SpeechDeviation, SpeechSubmission, SpeechResult]]:
    """Return one case per deviation, with a zero-deviation witness."""
    clean = _clean_submission()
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
    provider_voice = dc.replace(clean, voice=support.make_voice())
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
            SpeechDeviation.OUTPUT_FORMAT_SUBSTITUTED,
            clean,
            dc.replace(
                result,
                artefact=dc.replace(result.artefact, audio_format=_MP3_FORMAT),
            ),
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
        (
            SpeechDeviation.RENDER_NOT_PINNED,
            provider_voice,
            _result(provider_voice),
        ),
    ]


def test_deviation_truth_table_is_exact_and_complete() -> None:
    """Each mutation triggers exactly its deviation and every code has a row."""
    clean = _clean_submission()
    covered = set()

    assert not speech_result_deviations(clean, _result(clean)), (
        "Each mutation triggers exactly its deviation and every code has a row."
    )
    for expected, submission, result in _deviation_cases():
        actual = speech_result_deviations(submission, result)
        assert actual == (expected,), f"Expected only {expected} but got {actual}."
        covered.add(expected)
    assert covered == set(SpeechDeviation), (
        "Each mutation triggers exactly its deviation and every code has a row."
    )


def test_require_conformant_outcome_returns_same_object() -> None:
    """A conformant outcome is returned unchanged by identity."""
    submission = _submission()
    result = _result(submission)

    checked = require_conformant_outcome(submission, result)

    assert checked is result, "A conformant outcome is returned unchanged by identity."


def test_require_conformant_outcome_keeps_rejected_result() -> None:
    """A violation error carries the same outcome object and its codes."""
    submission = _submission()
    rejected = dc.replace(_result(submission), timings=None)

    with pytest.raises(SpeechContractViolationError) as excinfo:
        require_conformant_outcome(submission, rejected)

    assert excinfo.value.violations == (
        SpeechContractViolation.WORD_TIMINGS_MISSING,
    ), "A violation error carries the same outcome object and its codes."
    assert excinfo.value.outcome is rejected, (
        "A violation error carries the same outcome object and its codes."
    )


def test_resumed_pending_handle_conforms_from_itself() -> None:
    """A queued handle resumed from itself conforms when its submission matches."""
    submission = _submission(execution_mode=SpeechExecutionMode.QUEUED)
    pending = support.make_pending(submission)

    violations = speech_outcome_violations(
        submission,
        pending,
        resumed_from=pending,
    )

    assert not violations, (
        "A queued handle resumed from itself conforms when its submission matches."
    )

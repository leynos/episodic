"""Truth-table tests for the speech conformance policy.

The tests drive ``speech_outcome_violations``, ``speech_result_deviations``,
and ``require_conformant_outcome`` with the cases in
:mod:`speech_conformance_cases`, the format witnesses in
:mod:`speech_conformance_formats`, and the mutation factories in
:mod:`speech_conformance_mutations`.
"""

import dataclasses as dc
import typing as typ

import pytest

from episodic.speech.contracts import (
    SpeechContractViolation,
    SpeechContractViolationError,
    SpeechDeviation,
    SpeechExecutionMode,
    SpeechResult,
    TimingBasis,
    WordTiming,
    WordTimings,
    require_conformant_outcome,
    speech_outcome_violations,
    speech_result_deviations,
)
from tests import speech_conformance_cases as cases
from tests import speech_conformance_formats as formats
from tests import speech_conformance_mutations as mutations
from tests import speech_support as support

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_EXEMPTION_PARAMS = [
    pytest.param(factory, deviations, id=name)
    for name, factory, deviations in mutations.EXEMPTION_MUTATIONS
]


def _assert_truth_table[T](
    actuals: cabc.Iterable[tuple[T, tuple[T, ...]]],
    expected_codes: cabc.Set[T],
    message: str,
) -> None:
    """Assert each case reports only its code and every code is covered."""
    covered = set()
    for expected, actual in actuals:
        assert actual == (expected,), f"Expected only {expected} but got {actual}."
        covered.add(expected)
    assert covered == expected_codes, message


def test_violation_truth_table_is_exact_and_complete() -> None:
    """Each mutation triggers exactly its code and every code has a row."""
    message = "Each mutation triggers exactly its code and every code has a row."
    canonical = support.make_result()
    assert not speech_outcome_violations(support.make_submission(), canonical), message
    actuals = [
        (
            expected,
            speech_outcome_violations(
                submission,
                outcome,
                resumed_from=resumed_from,
            ),
        )
        for expected, submission, outcome, resumed_from in cases.violation_cases()
    ]
    _assert_truth_table(actuals, set(SpeechContractViolation), message)


def test_deviation_truth_table_is_exact_and_complete() -> None:
    """Each mutation triggers exactly its deviation and every code has a row."""
    message = "Each mutation triggers exactly its deviation and every code has a row."
    clean = cases.clean_submission()
    assert not speech_result_deviations(clean, support.make_result(clean)), message
    actuals = [
        (expected, speech_result_deviations(submission, result))
        for expected, submission, result in cases.deviation_cases()
    ]
    _assert_truth_table(actuals, set(SpeechDeviation), message)


@pytest.mark.parametrize(("factory", "expected_deviations"), _EXEMPTION_PARAMS)
def test_exemption_cases_are_conformant(
    factory: mutations.MutationFactory,
    expected_deviations: tuple[SpeechDeviation, ...],
) -> None:
    """A request exemption suppresses its violation but keeps its deviation."""
    submission, outcome, resumed_from = factory(cases.clean_submission())
    violations = speech_outcome_violations(
        submission,
        outcome,
        resumed_from=resumed_from,
    )

    assert not violations, "A request exemption suppresses its violation."
    assert isinstance(outcome, SpeechResult), (
        "A request exemption suppresses its violation."
    )
    deviations = speech_result_deviations(submission, outcome)
    assert deviations == expected_deviations, (
        "A request exemption suppresses its violation but keeps its deviation."
    )


def test_require_conformant_outcome_returns_same_object() -> None:
    """A conformant outcome is returned unchanged by identity."""
    submission = support.make_changed_submission()
    result = support.make_result(submission)

    checked = require_conformant_outcome(submission, result)

    assert checked is result, "A conformant outcome is returned unchanged by identity."


def test_require_conformant_outcome_keeps_rejected_result() -> None:
    """A violation error carries the same outcome object and its codes."""
    submission = support.make_changed_submission()
    rejected = dc.replace(support.make_result(submission), timings=None)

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
    submission = support.make_changed_submission(
        execution_mode=SpeechExecutionMode.QUEUED
    )
    pending = support.make_pending(submission)

    violations = speech_outcome_violations(
        submission,
        pending,
        resumed_from=pending,
    )

    assert not violations, (
        "A queued handle resumed from itself conforms when its submission matches."
    )


@pytest.mark.parametrize(
    ("words", "expected"),
    [
        pytest.param(
            (WordTiming(text="Word", start_ms=20, end_ms=10),),
            (SpeechContractViolation.WORD_TIMINGS_OUT_OF_RANGE,),
            id="reversed-offsets",
        ),
        pytest.param(
            (
                WordTiming(text="First", start_ms=100, end_ms=200),
                WordTiming(text="Second", start_ms=50, end_ms=150),
            ),
            (SpeechContractViolation.WORD_TIMINGS_OUT_OF_RANGE,),
            id="decreasing-starts",
        ),
        pytest.param(
            (WordTiming(text="Word", start_ms=0, end_ms=1050),),
            (),
            id="tolerance-boundary",
        ),
        pytest.param(
            (WordTiming(text="Word", start_ms=0, end_ms=1051),),
            (SpeechContractViolation.WORD_TIMINGS_OUT_OF_RANGE,),
            id="past-tolerance-boundary",
        ),
    ],
)
def test_word_timing_rules_are_independent(
    words: tuple[WordTiming, ...],
    expected: tuple[SpeechContractViolation, ...],
) -> None:
    """Each timing rule is judged independently at its boundary."""
    message = "Each timing rule is judged independently at its boundary."
    submission = support.make_changed_submission()
    result = dc.replace(
        support.make_result(submission),
        timings=WordTimings(basis=TimingBasis.REQUEST_TEXT, words=words),
    )

    assert speech_outcome_violations(submission, result) == expected, message


def test_each_format_mismatch_alone_is_substitution() -> None:
    """A single format-field mismatch is a forbidden substitution."""
    message = "A single format-field mismatch is a forbidden substitution."
    for requested, actual in formats.FORMAT_MISMATCHES:
        submission = support.make_changed_submission(
            output=dc.replace(
                support.make_output(),
                audio_format=requested,
            ),
        )
        result = support.make_result(submission)
        changed = dc.replace(
            result,
            artefact=dc.replace(result.artefact, audio_format=actual),
        )
        violations = speech_outcome_violations(submission, changed)
        assert violations == (SpeechContractViolation.FORMAT_SUBSTITUTION_FORBIDDEN,), (
            message
        )


def test_requested_absent_bit_rate_matches_any_actual_bit_rate() -> None:
    """A requested bit rate of None accepts any actual bit rate."""
    requested, actual = formats.REQUESTED_BIT_RATE_ANY
    submission = cases.clean_submission()
    submission = dc.replace(
        submission,
        output=dc.replace(submission.output, audio_format=requested),
    )
    result = support.make_result(submission)
    changed = dc.replace(
        result,
        artefact=dc.replace(result.artefact, audio_format=actual),
    )

    assert not speech_outcome_violations(submission, changed), (
        "A requested bit rate of None accepts any actual bit rate."
    )
    assert not speech_result_deviations(submission, changed), (
        "A requested bit rate of None accepts any actual bit rate."
    )

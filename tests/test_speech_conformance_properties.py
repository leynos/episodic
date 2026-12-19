"""Property tests for conformance policy metamorphic and totality laws."""

import dataclasses as dc

from hypothesis import event, given, settings
from hypothesis import strategies as st

from episodic.speech.contracts import (
    SpeechContractViolation,
    SpeechDeviation,
    SpeechOutcome,
    SpeechPending,
    SpeechResult,
    SpeechSubmission,
    SpeechWarning,
    SpeechWarningCode,
    speech_outcome_violations,
    speech_result_deviations,
)
from tests import speech_conformance_mutations as mutations
from tests import speech_strategies as strategies
from tests import speech_support as support

_WARNINGS = st.lists(
    st.builds(
        SpeechWarning,
        code=st.sampled_from(SpeechWarningCode),
        detail=st.sampled_from(["first warning", "second warning"]),
    ),
    max_size=3,
).map(tuple)


def test_mutation_table_covers_every_violation() -> None:
    """Every speech contract violation has a mutation row."""
    assert {code for code, _factory in mutations.MUTATIONS} == set(
        SpeechContractViolation
    ), "Every speech contract violation has a mutation row."


@given(
    base=strategies.submissions(),
    mutation=st.sampled_from(mutations.MUTATIONS),
    extra_warnings=_WARNINGS,
)
@settings(max_examples=40)
def test_warnings_never_waive_a_violation(
    base: SpeechSubmission,
    mutation: tuple[SpeechContractViolation, mutations.MutationFactory],
    extra_warnings: tuple[SpeechWarning, ...],
) -> None:
    """Adding warnings never removes a violation."""
    expected, factory = mutation
    event(f"mutation={expected.value}")
    honest = support.make_result(base)

    assert not speech_outcome_violations(base, honest), (
        "Adding warnings never removes a violation."
    )
    submission, outcome, resumed_from = factory(base)
    violations = speech_outcome_violations(
        submission,
        outcome,
        resumed_from=resumed_from,
    )
    assert violations == (expected,), "Adding warnings never removes a violation."
    if isinstance(outcome, SpeechResult):
        warned = dc.replace(
            outcome,
            warnings=outcome.warnings + extra_warnings,
        )
        after = speech_outcome_violations(
            submission,
            warned,
            resumed_from=resumed_from,
        )
        assert after == violations, "Adding warnings never removes a violation."


@given(
    submission=strategies.submissions(),
    outcome_submission=strategies.submissions(),
    handle_submission=strategies.submissions(),
)
@settings(max_examples=50)
def test_policy_is_total_on_independent_result_inputs(
    submission: SpeechSubmission,
    outcome_submission: SpeechSubmission,
    handle_submission: SpeechSubmission,
) -> None:
    """Policy functions return enum tuples for unrelated inputs."""
    result = support.make_result(outcome_submission)
    handle = support.make_pending(handle_submission)

    violations = speech_outcome_violations(
        submission,
        result,
        resumed_from=handle,
    )
    deviations = speech_result_deviations(submission, result)

    assert isinstance(violations, tuple), (
        "Policy functions return enum tuples for unrelated inputs."
    )
    assert all(isinstance(code, SpeechContractViolation) for code in violations), (
        "Policy functions return enum tuples for unrelated inputs."
    )
    assert isinstance(deviations, tuple), (
        "Policy functions return enum tuples for unrelated inputs."
    )
    assert all(isinstance(code, SpeechDeviation) for code in deviations), (
        "Policy functions return enum tuples for unrelated inputs."
    )


@given(
    submission=strategies.submissions(),
    outcome_submission=strategies.submissions(),
    handle_submission=strategies.submissions(),
)
@settings(max_examples=50)
def test_policy_is_total_on_independent_pending_inputs(
    submission: SpeechSubmission,
    outcome_submission: SpeechSubmission,
    handle_submission: SpeechSubmission,
) -> None:
    """Violation policy returns enum tuples for unrelated pending handles."""
    outcome: SpeechOutcome = support.make_pending(outcome_submission)
    handle = support.make_pending(handle_submission)

    violations = speech_outcome_violations(
        submission,
        outcome,
        resumed_from=handle,
    )

    assert isinstance(violations, tuple), (
        "Violation policy returns enum tuples for unrelated pending handles."
    )
    assert all(isinstance(code, SpeechContractViolation) for code in violations), (
        "Violation policy returns enum tuples for unrelated pending handles."
    )
    assert isinstance(outcome, SpeechPending), (
        "Violation policy returns enum tuples for unrelated pending handles."
    )

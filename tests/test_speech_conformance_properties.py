"""Property tests for conformance policy metamorphic and totality laws.

Hypothesis mutates valid submissions and outcomes with
:mod:`speech_conformance_mutations` and generated values from
:mod:`speech_strategies`, then asserts that the policy is total and reacts only
to the changed contract dimension. :mod:`test_speech_conformance` holds the
fixed truth-table cases.
"""

import dataclasses as dc

from hypothesis import event, given, settings
from hypothesis import strategies as st

from episodic.speech.contracts import (
    SpeechContractViolation,
    SpeechDeviation,
    SpeechExecutionMode,
    SpeechPending,
    SpeechResult,
    SpeechSubmission,
    SpeechWarning,
    SpeechWarningCode,
    speech_artefact_object_key,
    speech_outcome_violations,
    speech_request_fingerprint,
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


def _assert_violations_ordered(
    violations: tuple[SpeechContractViolation, ...],
    message: str,
) -> None:
    """Assert violation codes are unique and in enum order."""
    assert violations == tuple(
        code for code in SpeechContractViolation if code in violations
    ), message


def _expected_result_mismatches(
    submission: SpeechSubmission,
    result: SpeechResult,
    handle: SpeechPending,
) -> set[SpeechContractViolation]:
    """Return mismatch codes implied by unrelated result and handle inputs."""
    expected = set()
    if result.provenance.route != handle.route:
        expected.add(SpeechContractViolation.RESUME_ROUTE_MISMATCH)
    if result.idempotency_key != submission.idempotency_key:
        expected.add(SpeechContractViolation.IDEMPOTENCY_KEY_MISMATCH)
    if result.request_fingerprint != speech_request_fingerprint(submission):
        expected.add(SpeechContractViolation.REQUEST_FINGERPRINT_MISMATCH)
    if result.provenance.attempt != submission.attempt:
        expected.add(SpeechContractViolation.ATTEMPT_MISMATCH)
    if result.artefact.stored.object_key != speech_artefact_object_key(submission):
        expected.add(SpeechContractViolation.ARTEFACT_KEY_MISMATCH)
    return expected


def _expected_pending_violations(
    submission: SpeechSubmission,
    pending: SpeechPending,
    handle: SpeechPending,
) -> set[SpeechContractViolation]:
    """Return violation codes implied by unrelated pending and handle inputs."""
    expected = set()
    if pending.route != handle.route:
        expected.add(SpeechContractViolation.RESUME_ROUTE_MISMATCH)
    if pending.submission != submission:
        expected.add(SpeechContractViolation.SUBMISSION_MISMATCH)
    if submission.execution_mode in {
        SpeechExecutionMode.BLOCKING,
        SpeechExecutionMode.STREAMING,
    }:
        expected.add(SpeechContractViolation.PENDING_NOT_PERMITTED)
    return expected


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
    base=strategies.submissions(),
    exemption=st.sampled_from(mutations.EXEMPTION_MUTATIONS),
)
@settings(max_examples=40)
def test_exemption_mutations_never_produce_violations(
    base: SpeechSubmission,
    exemption: mutations.ExemptionMutation,
) -> None:
    """An exempted request change never triggers a contract violation."""
    name, factory, expected_deviations = exemption
    event(f"exemption={name}")
    submission, outcome, resumed_from = factory(base)
    violations = speech_outcome_violations(
        submission,
        outcome,
        resumed_from=resumed_from,
    )

    assert not violations, f"Exemption {name} suppressed no expected violation."
    if isinstance(outcome, SpeechResult):
        deviations = speech_result_deviations(submission, outcome)
        assert set(expected_deviations) <= set(deviations), (
            f"Exemption {name} did not report its expected deviation."
        )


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
    """Policy functions return ordered enum tuples for unrelated inputs."""
    result = support.make_result(outcome_submission)
    handle = support.make_pending(handle_submission)

    violations = speech_outcome_violations(
        submission,
        result,
        resumed_from=handle,
    )
    deviations = speech_result_deviations(submission, result)

    _assert_violations_ordered(
        violations,
        "Policy functions return ordered enum tuples for unrelated inputs.",
    )
    assert deviations == tuple(
        code for code in SpeechDeviation if code in deviations
    ), "Policy functions return ordered enum tuples for unrelated inputs."
    assert _expected_result_mismatches(submission, result, handle) <= set(violations), (
        "Unrelated result inputs report their identity mismatches."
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
    """Violation policy returns ordered enum tuples for unrelated pending handles."""
    pending = support.make_pending(outcome_submission)
    handle = support.make_pending(handle_submission)

    violations = speech_outcome_violations(
        submission,
        pending,
        resumed_from=handle,
    )

    _assert_violations_ordered(
        violations,
        "Violation policy returns ordered enum tuples for unrelated pending handles.",
    )
    assert _expected_pending_violations(submission, pending, handle) <= set(
        violations
    ), "Unrelated pending inputs report their shape mismatches."

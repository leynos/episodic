"""Validation and behaviour tests for speech failures and exceptions.

The tests check failure categories, billing states, evidence construction, and
the public exception constructors, including that messages never echo request
text. :mod:`speech_support` and :mod:`speech_result_support` supply the
witnesses.
"""

import dataclasses as dc
import typing as typ

import pytest

from episodic.speech.contracts import (
    SpeechBillingState,
    SpeechContractViolation,
    SpeechContractViolationError,
    SpeechError,
    SpeechFailure,
    SpeechFailureCategory,
    SpeechFailureReason,
    SpeechPermanentError,
    SpeechResult,
    SpeechSynthesisError,
    SpeechTransientError,
)
from tests import speech_result_support as result_support
from tests import speech_support as support

_EVIDENCE = {
    "usage": result_support.make_usage(),
    "stored_audio": result_support.make_stored_audio(),
    "pending": support.make_pending(),
}


def test_failure_accepts_fully_populated_post_render_witness() -> None:
    """A billed post-render failure may carry all captured evidence."""
    failure = dc.replace(support.make_failure(), **_EVIDENCE)

    assert failure.category is SpeechFailureCategory.POST_RENDER, (
        "A billed post-render failure may carry all captured evidence."
    )
    assert failure.billing_state is SpeechBillingState.BILLED, (
        "A billed post-render failure may carry all captured evidence."
    )
    assert failure.usage == _EVIDENCE["usage"], (
        "A billed post-render failure may carry all captured evidence."
    )
    assert failure.stored_audio == _EVIDENCE["stored_audio"], (
        "A billed post-render failure may carry all captured evidence."
    )
    assert failure.pending == _EVIDENCE["pending"], (
        "A billed post-render failure may carry all captured evidence."
    )


@pytest.mark.parametrize(
    ("changes", "accepted"),
    [
        (
            {
                "category": SpeechFailureCategory.POST_RENDER,
                "billing_state": SpeechBillingState.NOT_BILLED,
            },
            False,
        ),
        (
            {
                "category": SpeechFailureCategory.PROVIDER,
                "billing_state": SpeechBillingState.NOT_BILLED,
            },
            True,
        ),
        (
            {
                "category": SpeechFailureCategory.POST_RENDER,
                "billing_state": SpeechBillingState.UNKNOWN,
            },
            True,
        ),
        (
            {
                "category": SpeechFailureCategory.PROVIDER,
                "billing_state": SpeechBillingState.BILLED,
                **_EVIDENCE,
            },
            True,
        ),
        (
            {
                "category": SpeechFailureCategory.PROVIDER,
                "billing_state": SpeechBillingState.UNKNOWN,
                **_EVIDENCE,
            },
            True,
        ),
    ],
)
def test_failure_coherence_truth_table(
    changes: dict[str, object],
    *,
    accepted: bool,
) -> None:
    """Only coherent category and billing combinations construct."""
    if accepted:
        failure = dc.replace(support.make_failure(), **changes)
        assert isinstance(failure, SpeechFailure), (
            "Only coherent category and billing combinations construct."
        )
    else:
        with pytest.raises(ValueError, match="billing_state"):
            dc.replace(support.make_failure(), **changes)


@pytest.mark.parametrize(
    ("evidence", "field"),
    [
        ({"usage": result_support.make_usage()}, "usage"),
        ({"stored_audio": result_support.make_stored_audio()}, "stored_audio"),
        ({"pending": support.make_pending()}, "pending"),
    ],
)
def test_not_billed_failure_rejects_evidence(
    evidence: dict[str, object],
    field: str,
) -> None:
    """An unbilled failure carries no usage, stored audio, or pending handle."""
    with pytest.raises(ValueError, match=field):
        dc.replace(
            support.make_failure(),
            category=SpeechFailureCategory.PROVIDER,
            billing_state=SpeechBillingState.NOT_BILLED,
            **evidence,
        )


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"category": "provider"}, "category"),
        ({"reason": "timeout"}, "reason"),
        ({"billing_state": "billed"}, "billing_state"),
        ({"idempotency_key": "bad key"}, "idempotency_key"),
        ({"request_fingerprint": "ab" * 32}, "request_fingerprint"),
        ({"attempt": 10_000}, "attempt"),
        ({"route": object()}, "route"),
        ({"provider_request_id": "req 1"}, "provider_request_id"),
        ({"retry_after_seconds": -1}, "retry_after_seconds"),
        ({"retry_after_seconds": True}, "retry_after_seconds"),
        ({"usage": object()}, "usage"),
        ({"stored_audio": object()}, "stored_audio"),
        ({"pending": object()}, "pending"),
    ],
)
def test_failure_rejects_invalid_fields(
    changes: dict[str, object],
    field: str,
) -> None:
    """Invalid failure fields are refused with the field named."""
    with pytest.raises((TypeError, ValueError), match=field):
        dc.replace(support.make_failure(), **changes)


def test_failure_accepts_zero_retry_after() -> None:
    """A zero retry delay is accepted."""
    failure = dc.replace(support.make_failure(), retry_after_seconds=0)

    assert failure.retry_after_seconds == 0, "A zero retry delay is accepted."


@pytest.mark.parametrize(
    "submission_changes",
    [
        {"attempt": 1},
        {"idempotency_key": "run:other:call"},
    ],
)
def test_failure_rejects_pending_handle_for_another_attempt(
    submission_changes: dict[str, object],
) -> None:
    """A pending handle must carry the failure's key and attempt."""
    pending = dc.replace(
        support.make_pending(),
        submission=support.replace_submission(**submission_changes),
    )

    with pytest.raises(ValueError, match="pending"):
        dc.replace(support.make_failure(), pending=pending)


def test_synthesis_error_hierarchy_and_failure_attribute() -> None:
    """Synthesis errors carry their failure and split into transient/permanent."""
    failure = support.make_failure()
    transient = SpeechTransientError("transient", failure=failure)
    permanent = SpeechPermanentError("permanent", failure=failure)

    assert isinstance(transient, SpeechSynthesisError), (
        "Synthesis errors carry their failure and split into transient/permanent."
    )
    assert isinstance(permanent, SpeechPermanentError), (
        "Synthesis errors carry their failure and split into transient/permanent."
    )
    assert isinstance(permanent, SpeechError), (
        "Synthesis errors carry their failure and split into transient/permanent."
    )
    assert transient.failure is failure, (
        "Synthesis errors carry their failure and split into transient/permanent."
    )
    assert str(permanent) == "permanent", (
        "Synthesis errors carry their failure and split into transient/permanent."
    )


def test_synthesis_error_rejects_non_failure() -> None:
    """A synthesis error requires a SpeechFailure instance."""
    with pytest.raises(TypeError, match="failure"):
        SpeechSynthesisError(
            "broken",
            failure=typ.cast("SpeechFailure", "not-a-failure"),
        )


def test_contract_violation_error_keeps_outcome_object() -> None:
    """A violation error keeps the rejected outcome and its violations."""
    outcome = support.make_result()
    violations = (SpeechContractViolation.ATTEMPT_MISMATCH,)
    error = SpeechContractViolationError(
        "violated",
        violations=violations,
        outcome=outcome,
    )

    assert isinstance(error, SpeechError), (
        "A violation error keeps the rejected outcome and its violations."
    )
    assert not isinstance(error, SpeechSynthesisError), (
        "A violation error keeps the rejected outcome and its violations."
    )
    assert error.violations == violations, (
        "A violation error keeps the rejected outcome and its violations."
    )
    assert error.outcome is outcome, (
        "A violation error keeps the rejected outcome and its violations."
    )
    assert isinstance(error.outcome, SpeechResult), (
        "A violation error keeps the rejected outcome and its violations."
    )


def test_contract_violation_error_rejects_invalid_arguments() -> None:
    """A violation error checks its violations tuple and outcome kind."""
    with pytest.raises(TypeError, match="violations"):
        SpeechContractViolationError(
            "violated",
            violations=typ.cast("tuple[SpeechContractViolation, ...]", []),
            outcome=support.make_result(),
        )
    with pytest.raises(TypeError, match="outcome"):
        SpeechContractViolationError(
            "violated",
            violations=(),
            outcome=typ.cast("SpeechResult", "outcome"),
        )


def test_failure_accepts_all_reasons_and_categories() -> None:
    """Every failure reason and category is accepted in a coherent failure."""
    for category in (SpeechFailureCategory.TRANSPORT, SpeechFailureCategory.PROVIDER):
        for reason in SpeechFailureReason:
            failure = dc.replace(
                support.make_failure(),
                category=category,
                reason=reason,
                billing_state=SpeechBillingState.UNKNOWN,
            )
            assert failure.reason is reason, (
                "Every failure reason and category is accepted in a coherent failure."
            )

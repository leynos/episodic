"""Caller-side conformance policy for speech outcomes.

The policy compares a validated outcome with the immutable submission and, on
resumption, compares the outcome's route with the supplied ``resumed_from``
handle. It never raises on constructed values. The caller applies it at
submission and at resumption, so one definition serves every adapter.
"""

import typing as typ

from episodic.speech.contracts._conformance_enums import (
    SpeechContractViolation,  # ruff: ignore[typing-only-first-party-import]  # Re-exported at runtime by episodic.speech.contracts.
    SpeechDeviation,  # ruff: ignore[typing-only-first-party-import]  # Re-exported at runtime by episodic.speech.contracts.
)
from episodic.speech.contracts._conformance_helpers import (
    _DeviationContext,
    _ViolationContext,
)
from episodic.speech.contracts._deviation_checks import (
    DEVIATION_CHECKS as _DEVIATION_CHECKS,
)
from episodic.speech.contracts._violation_checks import (
    VIOLATION_CHECKS as _VIOLATION_CHECKS,
)
from episodic.speech.contracts.failures import SpeechContractViolationError

if typ.TYPE_CHECKING:
    from episodic.speech.contracts.results import (
        SpeechOutcome,
        SpeechPending,
        SpeechResult,
    )
    from episodic.speech.contracts.submission import SpeechSubmission


def speech_outcome_violations(
    submission: SpeechSubmission,
    outcome: SpeechOutcome,
    *,
    resumed_from: SpeechPending | None = None,
) -> tuple[SpeechContractViolation, ...]:
    """Return every violation of *submission* by *outcome* in enum order.

    Parameters
    ----------
    submission : SpeechSubmission
        Text-free evidence of the request being judged.
    outcome : SpeechOutcome
        Result or pending handle returned by an adapter.
    resumed_from : SpeechPending | None
        Handle the outcome was resumed from, when this is a resumption.

    Returns
    -------
    tuple[SpeechContractViolation, ...]
        Violation codes in :class:`SpeechContractViolation` order; empty when
        the outcome conforms.
    """
    context = _ViolationContext(
        submission=submission,
        outcome=outcome,
        resumed_from=resumed_from,
    )
    return tuple(code for code, check in _VIOLATION_CHECKS if check(context))


def speech_result_deviations(
    submission: SpeechSubmission,
    result: SpeechResult,
) -> tuple[SpeechDeviation, ...]:
    """Return every deviation of *result* from *submission* in enum order.

    Parameters
    ----------
    submission : SpeechSubmission
        Text-free evidence of the original request.
    result : SpeechResult
        Completed render to inspect.

    Returns
    -------
    tuple[SpeechDeviation, ...]
        Derived deviations in :class:`SpeechDeviation` order.
    """
    context = _DeviationContext(submission=submission, result=result)
    return tuple(code for code, check in _DEVIATION_CHECKS if check(context))


def require_conformant_outcome(
    submission: SpeechSubmission,
    outcome: SpeechOutcome,
    *,
    resumed_from: SpeechPending | None = None,
) -> SpeechOutcome:
    """Return *outcome* unchanged or raise on a contract violation.

    Parameters
    ----------
    submission : SpeechSubmission
        Text-free evidence of the request being judged.
    outcome : SpeechOutcome
        Result or pending handle returned by an adapter.
    resumed_from : SpeechPending | None
        Handle the outcome was resumed from, when this is a resumption.

    Returns
    -------
    SpeechOutcome
        The same *outcome* object when it conforms.

    Raises
    ------
    SpeechContractViolationError
        When the outcome violates *submission*; the error carries the same
        *outcome* object and the violation tuple.
    """
    violations = speech_outcome_violations(
        submission,
        outcome,
        resumed_from=resumed_from,
    )
    if violations:
        msg = "Speech outcome violates the speech contract."
        raise SpeechContractViolationError(
            msg,
            violations=violations,
            outcome=outcome,
        )
    return outcome

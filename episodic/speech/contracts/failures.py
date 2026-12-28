"""Failure classification and exceptions for speech synthesis.

A synthesis failure states whether the provider is known to have billed the
attempt and carries every evidence item captured before the fault. Coherence
rules reject failures that would make billing or resumption unsafe to trust.
"""

import dataclasses as dc
import enum
import typing as typ

from episodic.speech.contracts import _validation
from episodic.speech.contracts.results import (
    SpeechOutcome,
    SpeechPending,
    SpeechResult,
    StoredAudio,
)
from episodic.speech.contracts.usage import SpeechRoute, SpeechUsage

if typ.TYPE_CHECKING:
    from episodic.cost.primitives import IdempotencyKey
    from episodic.speech.contracts.conformance import SpeechContractViolation


class SpeechFailureCategory(enum.StrEnum):
    """Stage or domain in which a synthesis failure arose."""

    TRANSPORT = "transport"
    PROVIDER = "provider"
    CAPABILITY = "capability"
    POST_RENDER = "post_render"


class SpeechFailureReason(enum.StrEnum):
    """Specific reason a synthesis call failed."""

    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    AUTHENTICATION = "authentication"
    QUOTA_EXHAUSTED = "quota_exhausted"
    CONTENT_REJECTED = "content_rejected"
    MALFORMED_RESPONSE = "malformed_response"
    JOB_EXPIRED = "job_expired"
    UNSUPPORTED = "unsupported"


class SpeechBillingState(enum.StrEnum):
    """Whether the provider is known to have charged for the attempt."""

    NOT_BILLED = "not_billed"
    BILLED = "billed"
    UNKNOWN = "unknown"


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class SpeechFailure:
    """Billing and artefact evidence for a failed synthesis call.

    Attributes
    ----------
    category : SpeechFailureCategory
        Failure category.
    reason : SpeechFailureReason
        Specific failure reason.
    billing_state : SpeechBillingState
        Whether the provider is known to have billed.
    idempotency_key : IdempotencyKey
        Echo of the logical-call key.
    request_fingerprint : str
        Echo of the request fingerprint.
    attempt : int
        Echo of the attempt number.
    route : SpeechRoute
        Route that was called.
    provider_request_id : str | None
        Provider request identifier, when usable.
    retry_after_seconds : int | None
        Non-negative provider retry delay, when given.
    usage : SpeechUsage | None
        Usage captured before the fault.
    stored_audio : StoredAudio | None
        Stored bytes left in place for reconciliation.
    pending : SpeechPending | None
        Provider-held render that ``resume`` can fetch.
    """

    category: SpeechFailureCategory
    reason: SpeechFailureReason
    billing_state: SpeechBillingState
    idempotency_key: IdempotencyKey
    request_fingerprint: str
    attempt: int
    route: SpeechRoute
    provider_request_id: str | None = None
    retry_after_seconds: int | None = None
    usage: SpeechUsage | None = None
    stored_audio: StoredAudio | None = None
    pending: SpeechPending | None = None

    def __post_init__(self) -> None:
        """Validate echoed fields, evidence, and billing coherence."""
        _validate_fields(self)
        _validate_coherence(self)


def _validate_fields(failure: SpeechFailure) -> None:
    """Validate every scalar, enum, and optional evidence field."""
    _validation.require_instance(
        failure.category,
        SpeechFailureCategory,
        "category",
    )
    _validation.require_instance(failure.reason, SpeechFailureReason, "reason")
    _validation.require_instance(
        failure.billing_state,
        SpeechBillingState,
        "billing_state",
    )
    _validation.require_idempotency_key(failure.idempotency_key)
    _validation.require_digest(failure.request_fingerprint, "request_fingerprint")
    _validation.require_attempt(failure.attempt, "attempt")
    _validation.require_instance(failure.route, SpeechRoute, "route")
    if failure.provider_request_id is not None:
        _validation.require_token(failure.provider_request_id, "provider_request_id")
    if failure.retry_after_seconds is not None:
        _validation.require_non_negative_int(
            failure.retry_after_seconds,
            "retry_after_seconds",
        )
    _validation.require_optional_instance(failure.usage, SpeechUsage, "usage")
    _validation.require_optional_instance(
        failure.stored_audio,
        StoredAudio,
        "stored_audio",
    )
    _validation.require_optional_instance(
        failure.pending,
        SpeechPending,
        "pending",
    )


def _validate_coherence(failure: SpeechFailure) -> None:
    """Reject failures that contradict their billing state or handle."""
    _reject_post_render_unbilled(failure)
    if failure.billing_state is SpeechBillingState.NOT_BILLED:
        _reject_unbilled_evidence(failure)
    _validate_pending_owner(failure)


def _reject_post_render_unbilled(failure: SpeechFailure) -> None:
    """Reject a post-render failure that claims it was not billed."""
    if (
        failure.category is SpeechFailureCategory.POST_RENDER
        and failure.billing_state is SpeechBillingState.NOT_BILLED
    ):
        msg = "billing_state must not be not_billed for a post_render failure."
        raise ValueError(msg)


def _validate_pending_owner(failure: SpeechFailure) -> None:
    """Require a pending handle to echo the failure's key and attempt."""
    if failure.pending is None:
        return
    submission = failure.pending.submission
    if (
        submission.idempotency_key != failure.idempotency_key
        or submission.attempt != failure.attempt
    ):
        msg = "pending.submission must carry the failure's idempotency_key and attempt."
        raise ValueError(msg)


def _reject_unbilled_evidence(failure: SpeechFailure) -> None:
    """Reject usage, stored audio, or a handle on an unbilled failure."""
    if failure.usage is not None:
        msg = "usage must be None when billing_state is not_billed."
        raise ValueError(msg)
    if failure.stored_audio is not None:
        msg = "stored_audio must be None when billing_state is not_billed."
        raise ValueError(msg)
    if failure.pending is not None:
        msg = "pending must be None when billing_state is not_billed."
        raise ValueError(msg)


class SpeechError(Exception):
    """Base class for speech contract errors."""


class SpeechSynthesisError(SpeechError):
    """A synthesis failure carrying its :class:`SpeechFailure` evidence."""

    failure: SpeechFailure

    def __init__(self, message: str, *, failure: SpeechFailure) -> None:
        """Store the message and validated failure evidence.

        Parameters
        ----------
        message : str
            Diagnostic message. It must not contain script or transcript text.
        failure : SpeechFailure
            Failure evidence describing billing and any artefact captured
            before the fault.
        """
        _validation.require_instance(failure, SpeechFailure, "failure")
        super().__init__(message)
        self.failure = failure


class SpeechTransientError(SpeechSynthesisError):
    """A failure after which a later attempt may succeed."""


class SpeechPermanentError(SpeechSynthesisError):
    """A failure that a later attempt is not expected to resolve."""


class SpeechContractViolationError(SpeechError):
    """An outcome that violates its submission, kept with its evidence."""

    violations: tuple[SpeechContractViolation, ...]
    outcome: SpeechOutcome

    def __init__(
        self,
        message: str,
        *,
        violations: tuple[SpeechContractViolation, ...],
        outcome: SpeechOutcome,
    ) -> None:
        """Store the violation tuple and the rejected outcome object.

        Parameters
        ----------
        message : str
            Diagnostic message. It must not contain script or transcript text.
        violations : tuple[SpeechContractViolation, ...]
            Violations found for the rejected outcome, in enum order.
        outcome : SpeechOutcome
            Rejected ``SpeechResult`` or ``SpeechPending`` object, kept with
            its evidence.

        Raises
        ------
        TypeError
            If *violations* is not a tuple or *outcome* is not a result or
            pending handle.
        """
        if not isinstance(violations, tuple):
            msg = "violations must be a tuple."
            raise TypeError(msg)
        if not isinstance(outcome, SpeechResult | SpeechPending):
            msg = "outcome must be a SpeechResult or SpeechPending."
            raise TypeError(msg)
        super().__init__(message)
        self.violations = violations
        self.outcome = outcome

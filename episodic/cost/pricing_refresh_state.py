"""Refresh policy, failure classification, and scheduling state.

Keeping these pure rules out of the refresher lets the refresher stay a thin
supervisor and lets the scheduling table be tested without I/O.
"""

import dataclasses as dc
import datetime as dt
import typing as typ

from episodic.cost.pricing_discovery_ports import (
    BindingStatus,
    PricingDiscoveryRefusalError,
    PricingDocumentFetchError,
    PricingLedgerUnavailableError,
    PricingSnapshotIntegrityError,
)

if typ.TYPE_CHECKING:
    import random

    from episodic.cost.discovering_catalogue import BindingState

__all__ = [
    "DEFAULT_TRANSIENT_INITIAL_BACKOFF_SECONDS",
    "BindingSchedule",
    "RefreshContext",
    "RefreshOutcome",
    "RefreshPolicy",
    "advance_binding",
    "classify_refresh_failure",
    "transition_kind",
]

_REFUSAL_STRIKES = 3
_JITTER_FRACTION = 0.2
DEFAULT_TRANSIENT_INITIAL_BACKOFF_SECONDS = 15.0


_POSITIVE_TIMINGS = (
    "refresh_interval_seconds",
    "crash_backoff_seconds",
    "discovery_timeout_seconds",
    "max_staleness_seconds",
    "transient_initial_backoff_seconds",
    "retry_initial_seconds",
    "retry_max_seconds",
)


@dc.dataclass(frozen=True, slots=True)
class RefreshPolicy:
    """Timing and operational policy for the background pricing refresher.

    Attributes
    ----------
    refresh_interval_seconds : float
        Nominal delay between successful refreshes, in seconds.
    start_delay_seconds : float
        Maximum random delay before the first pass, in seconds.
    crash_backoff_seconds : float
        Delay after a pass crashes unexpectedly, in seconds.
    discovery_timeout_seconds : float
        Deadline covering one binding's fetch chain, in seconds.
    max_staleness_seconds : float
        Age after which a stale binding logs an error, in seconds.
    max_revisions_per_day : int
        Churn-breaker limit for revisions effective in one rolling day.
    transient_initial_backoff_seconds : float
        First transient retry delay before doubling, in seconds.
    retry_initial_seconds : float
        First retry delay for a refused or warming binding, in seconds.
    retry_max_seconds : float
        Largest refused or warming retry delay, in seconds.
    """

    refresh_interval_seconds: float = 3600.0
    start_delay_seconds: float = 5.0
    crash_backoff_seconds: float = 15.0
    discovery_timeout_seconds: float = 30.0
    max_staleness_seconds: float = 86_400.0
    max_revisions_per_day: int = 6
    transient_initial_backoff_seconds: float = DEFAULT_TRANSIENT_INITIAL_BACKOFF_SECONDS
    retry_initial_seconds: float = 60.0
    retry_max_seconds: float = 900.0

    def __post_init__(self) -> None:
        """Reject non-positive timings and limits that would spin the loop."""
        for field_name in _POSITIVE_TIMINGS:
            if getattr(self, field_name) <= 0:
                msg = f"RefreshPolicy.{field_name} must be positive."
                raise ValueError(msg)
        _validate_timing_bounds(self)
        if self.retry_max_seconds < self.retry_initial_seconds:
            msg = (
                "RefreshPolicy.retry_max_seconds must be at least "
                "retry_initial_seconds."
            )
            raise ValueError(msg)


def _validate_timing_bounds(policy: RefreshPolicy) -> None:
    """Reject a negative start delay or an empty daily revision limit."""
    if policy.start_delay_seconds < 0:
        msg = "RefreshPolicy.start_delay_seconds must be non-negative."
        raise ValueError(msg)
    if policy.max_revisions_per_day < 1:
        msg = "RefreshPolicy.max_revisions_per_day must be at least one."
        raise ValueError(msg)
    if policy.transient_initial_backoff_seconds > policy.refresh_interval_seconds:
        msg = (
            "RefreshPolicy.transient_initial_backoff_seconds must not exceed "
            "refresh_interval_seconds."
        )
        raise ValueError(msg)


@dc.dataclass(frozen=True, slots=True)
class RefreshOutcome:
    """Result of one binding attempt before state and metric updates."""

    success: bool
    transient: bool = False
    category: str = "ok"
    detail: str | None = None
    churn_blocked: bool = False


@dc.dataclass(frozen=True, slots=True)
class RefreshContext:
    """Clock, policy, random source, and process start for one decision."""

    now: dt.datetime
    policy: RefreshPolicy
    rng: random.Random
    started_at: dt.datetime | None = None


@dc.dataclass(frozen=True, slots=True)
class BindingSchedule:
    """Per-binding next-attempt, failure-streak, and alert-marker state."""

    next_attempt_at: dt.datetime | None = None
    transient_streak: int = 0
    permanent_streak: int = 0
    retry_delay_seconds: float | None = None
    staleness_alerted: bool = False

    def is_due(self, now: dt.datetime) -> bool:
        """Return whether the binding is due for an attempt at *now*."""
        return self.next_attempt_at is None or self.next_attempt_at <= now


def _failure(
    category: str,
    *,
    transient: bool,
    detail: str | None,
) -> RefreshOutcome:
    """Build a failed refresh outcome for one classified exception."""
    return RefreshOutcome(
        success=False,
        transient=transient,
        category=category,
        detail=detail,
    )


def classify_refresh_failure(exc: BaseException) -> RefreshOutcome:
    """Classify a discovery or recording failure as transient or permanent."""
    match exc:
        case TimeoutError():
            return RefreshOutcome(
                success=False,
                transient=True,
                category="timeout",
                detail=str(exc) or None,
            )
        case PricingLedgerUnavailableError():
            return _failure("ledger_unavailable", transient=True, detail=str(exc))
        case PricingSnapshotIntegrityError():
            return _failure("ledger_integrity", transient=False, detail=str(exc))
        case PricingDiscoveryRefusalError():
            return _failure(exc.category, transient=exc.retryable, detail=str(exc))
        case PricingDocumentFetchError():
            return _failure(exc.category, transient=exc.is_transient, detail=str(exc))
        case _:
            raise exc


def _jittered(seconds: float, rng: random.Random) -> float:
    """Apply the configured symmetric scheduling jitter."""
    return seconds * (1.0 + rng.uniform(-_JITTER_FRACTION, _JITTER_FRACTION))


def _transient_delay(streak: int, policy: RefreshPolicy) -> float:
    """Return the capped transient backoff before jitter."""
    delay = policy.transient_initial_backoff_seconds
    for _ in range(max(0, streak - 1)):
        if delay >= policy.refresh_interval_seconds:
            break
        delay *= 2.0
    return min(policy.refresh_interval_seconds, delay)


def _retry_delay(previous: float | None, policy: RefreshPolicy) -> float:
    """Return the next refused or warming retry delay before jitter."""
    if previous is None:
        return policy.retry_initial_seconds
    return min(policy.retry_max_seconds, previous * 2.0)


def _stale_age(
    state: BindingState,
    started_at: dt.datetime | None,
    now: dt.datetime,
) -> float | None:
    """Return the age since success or process start, if either is known."""
    anchor = state.last_success_at or started_at
    return None if anchor is None else max(0.0, (now - anchor).total_seconds())


def _fresh_transition(
    current: BindingState,
    context: RefreshContext,
) -> tuple[BindingState, BindingSchedule]:
    """Return the state and schedule produced by a successful discovery."""
    updated = dc.replace(
        current,
        status=BindingStatus.FRESH,
        last_success_at=context.now,
        refused_since=None,
        refusal_category=None,
        refusal_detail=None,
    )
    delay = _jittered(context.policy.refresh_interval_seconds, context.rng)
    return updated, BindingSchedule(
        next_attempt_at=context.now + dt.timedelta(seconds=delay)
    )


def _refused_transition(
    current: BindingState,
    schedule: BindingSchedule,
    outcome: RefreshOutcome,
    context: RefreshContext,
) -> tuple[BindingState, BindingSchedule]:
    """Return the state and schedule for a failure while already refused."""
    delay = _retry_delay(schedule.retry_delay_seconds, context.policy)
    updated = (
        current
        if outcome.transient
        else dc.replace(
            current,
            refusal_category=outcome.category,
            refusal_detail=outcome.detail,
        )
    )
    return updated, BindingSchedule(
        next_attempt_at=context.now + dt.timedelta(seconds=delay),
        transient_streak=0,
        permanent_streak=(
            schedule.permanent_streak
            if outcome.transient
            else schedule.permanent_streak + 1
        ),
        retry_delay_seconds=delay,
    )


def _stale_transition(
    current: BindingState,
    schedule: BindingSchedule,
    context: RefreshContext,
) -> tuple[BindingState, BindingSchedule]:
    """Return the state and schedule produced by a transient failure."""
    streak = schedule.transient_streak + 1
    delay = _jittered(_transient_delay(streak, context.policy), context.rng)
    alerted = (
        schedule.staleness_alerted if current.status is BindingStatus.STALE else False
    )
    return dc.replace(current, status=BindingStatus.STALE), BindingSchedule(
        next_attempt_at=context.now + dt.timedelta(seconds=delay),
        transient_streak=streak,
        staleness_alerted=alerted,
    )


def _permanent_transition(
    current: BindingState,
    schedule: BindingSchedule,
    outcome: RefreshOutcome,
    context: RefreshContext,
) -> tuple[BindingState, BindingSchedule]:
    """Return the state and schedule for a non-transient failure not yet refused."""
    streak = schedule.permanent_streak + 1
    if not current.revisions or streak >= _REFUSAL_STRIKES:
        delay = context.policy.retry_initial_seconds
        updated = dc.replace(
            current,
            status=BindingStatus.REFUSED,
            refused_since=context.now,
            refusal_category=outcome.category,
            refusal_detail=outcome.detail,
        )
        return updated, BindingSchedule(
            next_attempt_at=context.now + dt.timedelta(seconds=delay),
            permanent_streak=streak,
            retry_delay_seconds=delay,
        )
    if current.status is BindingStatus.WARMING:
        delay = _retry_delay(schedule.retry_delay_seconds, context.policy)
        retry = delay
    else:
        delay = context.policy.retry_initial_seconds
        retry = schedule.retry_delay_seconds
    alerted = (
        schedule.staleness_alerted if current.status is BindingStatus.STALE else False
    )
    return current, BindingSchedule(
        next_attempt_at=context.now + dt.timedelta(seconds=delay),
        permanent_streak=streak,
        retry_delay_seconds=retry,
        staleness_alerted=alerted,
    )


def advance_binding(
    current: BindingState,
    schedule: BindingSchedule,
    outcome: RefreshOutcome,
    context: RefreshContext,
) -> tuple[BindingState, BindingSchedule]:
    """Return binding state and schedule after one refresh outcome.

    Parameters
    ----------
    current : BindingState
        State installed before this attempt.
    schedule : BindingSchedule
        Scheduling state before this attempt.
    outcome : RefreshOutcome
        Classified result of this attempt.
    context : RefreshContext
        Clock, policy, random source, and process start for the transition.

    Returns
    -------
    tuple[BindingState, BindingSchedule]
        Updated immutable binding state and schedule.
    """
    if outcome.success:
        updated, next_schedule = _fresh_transition(current, context)
    elif current.status is BindingStatus.REFUSED:
        updated, next_schedule = _refused_transition(
            current, schedule, outcome, context
        )
    elif outcome.transient:
        updated, next_schedule = _stale_transition(current, schedule, context)
    else:
        updated, next_schedule = _permanent_transition(
            current, schedule, outcome, context
        )
    if _alarm_due(updated, next_schedule, context):
        next_schedule = dc.replace(next_schedule, staleness_alerted=True)
    return updated, next_schedule


def _alarm_due(
    state: BindingState,
    schedule: BindingSchedule,
    context: RefreshContext,
) -> bool:
    """Return whether *schedule* should newly mark a stale alarm."""
    if schedule.staleness_alerted or state.status is not BindingStatus.STALE:
        return False
    age = _stale_age(state, context.started_at, context.now)
    return age is not None and age > context.policy.max_staleness_seconds


def transition_kind(
    previous: BindingState,
    updated: BindingState,
) -> str | None:
    """Return the log event for a state or refusal change, if any."""
    if updated.status is not previous.status:
        if updated.status is BindingStatus.FRESH:
            return "fresh"
        if updated.status is BindingStatus.STALE:
            return "stale"
        return "refused"
    if (
        updated.status is BindingStatus.REFUSED
        and previous.refusal_category != updated.refusal_category
    ):
        return "refused"
    return None

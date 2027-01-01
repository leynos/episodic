"""Classify non-terminal generation runs as healthy, reclaimable, or stuck.

The module is the single statement of both rules that recovery relies on:
:func:`is_reclaimable` defines eligibility, so the SQL candidate query can be
tested against it, and :func:`classify_run_liveness` defines stuckness through
the ordered rule table. Both take one instant supplied by the caller, so a
sweep decides on the database's clock rather than its own.
"""

import dataclasses as dc
import datetime as dt
import enum
import typing as typ

from .domain_enums import GenerationRunStatus

if typ.TYPE_CHECKING:
    import uuid


class StuckReason(enum.StrEnum):
    """Why a non-terminal run is considered stuck."""

    PENDING_UNCLAIMED = "pending_unclaimed"
    REVIEW_OVERDUE = "review_overdue"
    UNLEASED = "unleased"


class LivenessState(enum.StrEnum):
    """Liveness verdict for one non-terminal generation run."""

    HEALTHY = "healthy"
    RECLAIMABLE = "reclaimable"
    STUCK = "stuck"


@dc.dataclass(frozen=True, slots=True)
class RunObservation:
    """Non-terminal run state read for one liveness decision.

    Attributes
    ----------
    run_id : uuid.UUID
        Identifier of the observed run.
    status : GenerationRunStatus
        Current lifecycle status. Terminal observations are rejected by the
        classifier.
    created_at : dt.datetime
        Instant the run was created.
    updated_at : dt.datetime
        Instant the run was last updated.
    started_at : dt.datetime | None
        Instant execution started, when the run has been claimed.
    lease_expires_at : dt.datetime | None
        Instant the execution lease expires, when one was written.
    oldest_open_checkpoint_at : dt.datetime | None
        Creation instant of the oldest checkpoint in ``created``, when the
        run has an open review checkpoint.
    """

    run_id: uuid.UUID
    status: GenerationRunStatus
    created_at: dt.datetime
    updated_at: dt.datetime
    started_at: dt.datetime | None = None
    lease_expires_at: dt.datetime | None = None
    oldest_open_checkpoint_at: dt.datetime | None = None


@dc.dataclass(frozen=True, slots=True)
class StuckRunPolicy:
    """Thresholds that turn an observation into a stuck verdict.

    Attributes
    ----------
    pending_unclaimed_after : dt.timedelta
        How long an unclaimed pending run may wait before it is stuck.
    review_overdue_after : dt.timedelta
        How long an open checkpoint may await review before it is overdue.
    unleased_after : dt.timedelta
        How long any other non-terminal state may persist without a lease
        before it is stuck.
    overdue_after : dt.timedelta
        How long a reclaimable run's expired lease must sit before the
        remaining backlog counts as overdue.
    """

    pending_unclaimed_after: dt.timedelta = dt.timedelta(hours=4)
    review_overdue_after: dt.timedelta = dt.timedelta(hours=72)
    unleased_after: dt.timedelta = dt.timedelta(minutes=15)
    overdue_after: dt.timedelta = dt.timedelta(minutes=15)

    def __post_init__(self) -> None:
        """Reject non-positive thresholds."""
        thresholds = (
            ("pending_unclaimed_after", self.pending_unclaimed_after),
            ("review_overdue_after", self.review_overdue_after),
            ("unleased_after", self.unleased_after),
            ("overdue_after", self.overdue_after),
        )
        for name, value in thresholds:
            if value <= dt.timedelta(0):
                msg = f"{name} must be a positive timedelta."
                raise ValueError(msg)


@dc.dataclass(frozen=True, slots=True)
class RunLiveness:
    """Verdict for one observed run.

    Attributes
    ----------
    state : LivenessState
        Healthy, reclaimable, or stuck.
    reason : StuckReason | None
        Why the run is stuck; ``None`` for healthy and reclaimable runs.
    since : dt.datetime | None
        Instant the reported condition began, as the classifier measured it;
        ``None`` when no condition applies.
    is_overdue : bool
        For a reclaimable run, whether its lease expired at least the
        policy's overdue interval ago. Always ``False`` for other states.
    """

    state: LivenessState
    reason: StuckReason | None = None
    since: dt.datetime | None = None
    is_overdue: bool = False

    def __post_init__(self) -> None:
        """Keep the reason and state consistent."""
        if self.state is LivenessState.STUCK and self.reason is None:
            msg = "a stuck verdict requires a reason."
            raise ValueError(msg)
        if self.state is not LivenessState.STUCK and self.reason is not None:
            msg = "only a stuck verdict may carry a reason."
            raise ValueError(msg)


def is_reclaimable(observation: RunObservation, *, now: dt.datetime) -> bool:
    """Return whether a run is eligible for automatic reclamation.

    This is the single Python statement of eligibility. A run qualifies when
    it is ``running``, has a lease at or before ``now``, and has no open
    checkpoint. The SQL candidate query is tested against this predicate.

    Parameters
    ----------
    observation : RunObservation
        Non-terminal run state to test.
    now : dt.datetime
        Single instant eligibility is decided at.

    Returns
    -------
    bool
        ``True`` when the run may be failed by lease reclamation.

    Examples
    --------
    >>> import datetime as dt
    >>> import uuid
    >>> instant = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.UTC)
    >>> observation = RunObservation(
    ...     run_id=uuid.UUID(int=0),
    ...     status=GenerationRunStatus.RUNNING,
    ...     created_at=instant - dt.timedelta(hours=1),
    ...     updated_at=instant - dt.timedelta(minutes=5),
    ...     lease_expires_at=instant,
    ... )
    >>> is_reclaimable(observation, now=instant)
    True
    """
    if observation.oldest_open_checkpoint_at is not None:
        return False
    lease_expires_at = observation.lease_expires_at
    return (
        observation.status is GenerationRunStatus.RUNNING
        and lease_expires_at is not None
        and lease_expires_at <= now
    )


def classify_run_liveness(
    observation: RunObservation,
    policy: StuckRunPolicy,
    *,
    now: dt.datetime,
) -> RunLiveness:
    """Classify one non-terminal run by the ordered liveness rule table.

    The first matching rule wins and every "at least" comparison is inclusive.
    A terminal observation raises ``ValueError``.

    Parameters
    ----------
    observation : RunObservation
        Run state to classify.
    policy : StuckRunPolicy
        Age thresholds that decide stuckness and backlog overdueness.
    now : dt.datetime
        Single instant the classification is made at.

    Returns
    -------
    RunLiveness
        The state, optional stuck reason, onset instant, and overdue marker.

    Raises
    ------
    ValueError
        If the observation describes a terminal run.

    Examples
    --------
    >>> import datetime as dt
    >>> import uuid
    >>> instant = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.UTC)
    >>> observation = RunObservation(
    ...     run_id=uuid.UUID(int=0),
    ...     status=GenerationRunStatus.RUNNING,
    ...     created_at=instant - dt.timedelta(minutes=10),
    ...     updated_at=instant,
    ...     lease_expires_at=instant + dt.timedelta(minutes=10),
    ... )
    >>> classify_run_liveness(observation, StuckRunPolicy(), now=instant).state
    <LivenessState.HEALTHY: 'healthy'>
    """
    if observation.status.is_terminal():
        msg = f"cannot classify terminal generation run {observation.run_id}."
        raise ValueError(msg)

    pre_review = _pre_review_liveness(observation, policy, now)
    if pre_review is not None:
        return pre_review
    return _runtime_liveness(observation, policy, now)


def _pre_review_liveness(
    observation: RunObservation,
    policy: StuckRunPolicy,
    now: dt.datetime,
) -> RunLiveness | None:
    """Apply pending and open-checkpoint rules before runtime rules."""
    if observation.status is GenerationRunStatus.PENDING:
        return _age_liveness(
            now,
            observation.created_at,
            policy.pending_unclaimed_after,
            StuckReason.PENDING_UNCLAIMED,
        )
    opened_at = observation.oldest_open_checkpoint_at
    if opened_at is None:
        return None
    return _age_liveness(
        now,
        opened_at,
        policy.review_overdue_after,
        StuckReason.REVIEW_OVERDUE,
    )


def _age_liveness(
    now: dt.datetime,
    since: dt.datetime,
    threshold: dt.timedelta,
    reason: StuckReason,
) -> RunLiveness:
    """Classify a timed condition as stuck once its age reaches the threshold."""
    if now - since >= threshold:
        return RunLiveness(state=LivenessState.STUCK, reason=reason, since=since)
    return RunLiveness(state=LivenessState.HEALTHY)


def _runtime_liveness(
    observation: RunObservation,
    policy: StuckRunPolicy,
    now: dt.datetime,
) -> RunLiveness:
    """Apply the reclaimability and unleased rules to a run without review."""
    if is_reclaimable(observation, now=now):
        lease_expires_at = typ.cast("dt.datetime", observation.lease_expires_at)
        return RunLiveness(
            state=LivenessState.RECLAIMABLE,
            since=lease_expires_at,
            is_overdue=now - lease_expires_at >= policy.overdue_after,
        )
    if _has_live_lease(observation, now=now):
        return RunLiveness(state=LivenessState.HEALTHY)
    # Rows 7 and 8: running without a lease, or any paused run, whatever its
    # lease. No production code writes either today.
    unleased_since = _unleased_since(observation)
    if now - unleased_since >= policy.unleased_after:
        return RunLiveness(
            state=LivenessState.STUCK,
            reason=StuckReason.UNLEASED,
            since=unleased_since,
        )
    return RunLiveness(state=LivenessState.HEALTHY)


def _unleased_since(observation: RunObservation) -> dt.datetime:
    """Return the instant a lease-less state began."""
    if observation.started_at is not None:
        return observation.started_at
    return observation.updated_at or observation.created_at


def _has_live_lease(observation: RunObservation, *, now: dt.datetime) -> bool:
    """Return whether a running run holds a lease that expires after now."""
    if observation.status is not GenerationRunStatus.RUNNING:
        return False
    lease = observation.lease_expires_at
    if lease is None:
        return False
    return lease > now


__all__ = [
    "LivenessState",
    "RunLiveness",
    "RunObservation",
    "StuckReason",
    "StuckRunPolicy",
    "classify_run_liveness",
    "is_reclaimable",
]

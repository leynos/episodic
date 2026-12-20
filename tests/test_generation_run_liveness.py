"""Property and boundary tests for generation-run liveness classification."""

import dataclasses as dc
import datetime as dt
import typing as typ
import uuid

import pytest

from episodic.canonical.domain_enums import GenerationRunStatus
from episodic.canonical.generation_run_liveness import (
    LivenessState,
    RunLiveness,
    RunObservation,
    StuckReason,
    StuckRunPolicy,
    classify_run_liveness,
    is_reclaimable,
)

BASE = dt.datetime(2026, 12, 18, 10, 0, tzinfo=dt.UTC)
NOW = BASE
POLICY = StuckRunPolicy()
NON_TERMINAL = (
    GenerationRunStatus.PENDING,
    GenerationRunStatus.RUNNING,
    GenerationRunStatus.PAUSED,
)
TERMINAL = (
    GenerationRunStatus.SUCCEEDED,
    GenerationRunStatus.FAILED,
    GenerationRunStatus.CANCELLED,
)


class _ObservationOverrides(typ.TypedDict, total=False):
    """Optional fields accepted by :func:`_observation`."""

    status: GenerationRunStatus
    created_at: dt.datetime
    updated_at: dt.datetime | None
    started_at: dt.datetime | None
    lease_expires_at: dt.datetime | None
    oldest_open_checkpoint_at: dt.datetime | None


def _observation(**overrides: typ.Unpack[_ObservationOverrides]) -> RunObservation:
    """Build one deterministic observation."""
    created_at = overrides.get("created_at", NOW)
    updated_at = overrides.get("updated_at")
    return RunObservation(
        run_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        status=overrides.get("status", GenerationRunStatus.PENDING),
        created_at=created_at,
        updated_at=created_at if updated_at is None else updated_at,
        started_at=overrides.get("started_at"),
        lease_expires_at=overrides.get("lease_expires_at"),
        oldest_open_checkpoint_at=overrides.get("oldest_open_checkpoint_at"),
    )


def test_policy_defaults_and_positive_validation() -> None:
    """The four default thresholds match Table 2 and reject non-positive values."""
    assert StuckRunPolicy() == StuckRunPolicy(
        pending_unclaimed_after=dt.timedelta(hours=4),
        review_overdue_after=dt.timedelta(hours=72),
        unleased_after=dt.timedelta(minutes=15),
        overdue_after=dt.timedelta(minutes=15),
    ), StuckRunPolicy()
    for field_name in (
        "pending_unclaimed_after",
        "review_overdue_after",
        "unleased_after",
        "overdue_after",
    ):
        with pytest.raises(ValueError, match=field_name):
            StuckRunPolicy(**{field_name: dt.timedelta(0)})
        with pytest.raises(ValueError, match=field_name):
            StuckRunPolicy(**{field_name: dt.timedelta(seconds=-1)})


def test_run_liveness_rejects_inconsistent_reason() -> None:
    """A stuck verdict requires a reason; other verdicts forbid one."""
    with pytest.raises(ValueError, match="reason"):
        RunLiveness(state=LivenessState.STUCK)
    with pytest.raises(ValueError, match="reason"):
        RunLiveness(state=LivenessState.HEALTHY, reason=StuckReason.UNLEASED)


@pytest.mark.parametrize(
    ("status", "lease_delta", "has_checkpoint", "expected"),
    [
        (GenerationRunStatus.RUNNING, dt.timedelta(0), False, True),
        (GenerationRunStatus.RUNNING, dt.timedelta(seconds=-1), False, True),
        (GenerationRunStatus.RUNNING, dt.timedelta(seconds=1), False, False),
        (GenerationRunStatus.RUNNING, None, False, False),
        (GenerationRunStatus.RUNNING, dt.timedelta(0), True, False),
        (GenerationRunStatus.PAUSED, dt.timedelta(seconds=-1), False, False),
        (GenerationRunStatus.PENDING, dt.timedelta(seconds=-1), False, False),
    ],
)
def test_is_reclaimable_matches_eligibility_rule(
    status: GenerationRunStatus,
    lease_delta: dt.timedelta | None,
    has_checkpoint: int,
    expected: int,
) -> None:
    """Eligibility requires running, a non-null lease at or before now, no review."""
    lease = None if lease_delta is None else NOW + lease_delta
    observation = _observation(
        status=status,
        lease_expires_at=lease,
        oldest_open_checkpoint_at=NOW if has_checkpoint else None,
    )
    assert is_reclaimable(observation, now=NOW) == bool(expected), is_reclaimable(
        observation, now=NOW
    )


@pytest.mark.parametrize("status", TERMINAL)
def test_terminal_observation_raises(status: GenerationRunStatus) -> None:
    """Terminal runs have no liveness verdict."""
    with pytest.raises(ValueError, match="terminal"):
        classify_run_liveness(
            _observation(status=status),
            POLICY,
            now=NOW,
        )


def test_pending_boundaries_are_inclusive() -> None:
    """Pending unclaimed starts exactly at the threshold."""
    threshold = POLICY.pending_unclaimed_after
    for delta, expected in (
        (threshold - dt.timedelta(seconds=1), LivenessState.HEALTHY),
        (threshold, LivenessState.STUCK),
        (threshold + dt.timedelta(seconds=1), LivenessState.STUCK),
    ):
        verdict = classify_run_liveness(
            _observation(created_at=NOW - delta),
            POLICY,
            now=NOW,
        )
        assert verdict.state is expected, verdict.state
        if expected is LivenessState.STUCK:
            assert verdict.reason is StuckReason.PENDING_UNCLAIMED, verdict.reason
            assert verdict.since == NOW - delta, verdict.since
            assert verdict.is_overdue is False, verdict.is_overdue


def test_pending_rule_precedes_open_checkpoint_rule() -> None:
    """A pending run is classified pending before review rules are considered."""
    old_checkpoint = _observation(
        status=GenerationRunStatus.PENDING,
        created_at=NOW,
        oldest_open_checkpoint_at=NOW - dt.timedelta(hours=100),
    )
    assert classify_run_liveness(old_checkpoint, POLICY, now=NOW) == RunLiveness(
        state=LivenessState.HEALTHY
    ), "pending must take precedence over review"
    old_pending = _observation(
        status=GenerationRunStatus.PENDING,
        created_at=NOW - dt.timedelta(hours=5),
        oldest_open_checkpoint_at=NOW - dt.timedelta(hours=100),
    )
    assert classify_run_liveness(old_pending, POLICY, now=NOW) == RunLiveness(
        state=LivenessState.STUCK,
        reason=StuckReason.PENDING_UNCLAIMED,
        since=NOW - dt.timedelta(hours=5),
    ), "old pending must be stuck unclaimed"


def test_review_boundaries_are_inclusive_and_use_oldest_checkpoint() -> None:
    """Review overdue begins exactly at the threshold from the oldest checkpoint."""
    threshold = POLICY.review_overdue_after
    for delta, expected in (
        (threshold - dt.timedelta(seconds=1), LivenessState.HEALTHY),
        (threshold, LivenessState.STUCK),
        (threshold + dt.timedelta(seconds=1), LivenessState.STUCK),
    ):
        observed_at = NOW - delta
        verdict = classify_run_liveness(
            _observation(
                status=GenerationRunStatus.RUNNING,
                lease_expires_at=NOW - dt.timedelta(hours=2),
                oldest_open_checkpoint_at=observed_at,
            ),
            POLICY,
            now=NOW,
        )
        assert verdict.state is expected, verdict.state
        if expected is LivenessState.STUCK:
            assert verdict.reason is StuckReason.REVIEW_OVERDUE, verdict.reason
            assert verdict.since == observed_at, verdict.since
            assert verdict.is_overdue is False, verdict.is_overdue


def test_reclaimable_overdue_boundary_does_not_change_verdict() -> None:
    """The overdue flag starts at the overdue threshold but stays reclaimable."""
    threshold = POLICY.overdue_after
    for delta, expected_overdue in (
        (threshold - dt.timedelta(seconds=1), False),
        (threshold, True),
        (threshold + dt.timedelta(seconds=1), True),
    ):
        lease = NOW - delta
        verdict = classify_run_liveness(
            _observation(
                status=GenerationRunStatus.RUNNING,
                lease_expires_at=lease,
            ),
            POLICY,
            now=NOW,
        )
        assert verdict == RunLiveness(
            state=LivenessState.RECLAIMABLE,
            since=lease,
            is_overdue=expected_overdue,
        ), verdict


@pytest.mark.parametrize(
    ("status", "lease_delta"),
    [
        (GenerationRunStatus.RUNNING, None),
        (GenerationRunStatus.PAUSED, dt.timedelta(hours=1)),
        (GenerationRunStatus.PAUSED, dt.timedelta(hours=-1)),
    ],
)
def test_unleased_boundaries_and_anchor_precedence(
    status: GenerationRunStatus,
    lease_delta: dt.timedelta | None,
) -> None:
    """Rows 7 and 8 measure from started_at, then updated_at, then created_at."""
    threshold = POLICY.unleased_after
    started = NOW - threshold
    base = _observation(
        status=status,
        created_at=NOW - dt.timedelta(hours=3),
        updated_at=NOW - dt.timedelta(hours=2),
        started_at=started,
        lease_expires_at=None if lease_delta is None else NOW + lease_delta,
    )
    verdict = classify_run_liveness(base, POLICY, now=NOW)
    assert verdict == RunLiveness(
        state=LivenessState.STUCK,
        reason=StuckReason.UNLEASED,
        since=started,
    ), verdict
    no_started = dc.replace(base, started_at=None)
    verdict = classify_run_liveness(no_started, POLICY, now=NOW)
    assert verdict.since == NOW - dt.timedelta(hours=2), verdict.since
    no_updated = dc.replace(
        no_started,
        updated_at=typ.cast("dt.datetime", None),
    )
    verdict = classify_run_liveness(no_updated, POLICY, now=NOW)
    assert verdict.since == NOW - dt.timedelta(hours=3), verdict.since
    young = dc.replace(
        base,
        started_at=NOW - threshold + dt.timedelta(seconds=1),
    )
    assert classify_run_liveness(young, POLICY, now=NOW) == RunLiveness(
        state=LivenessState.HEALTHY
    ), classify_run_liveness(young, POLICY, now=NOW)


def test_healthy_running_lease_after_now_is_healthy() -> None:
    """A live running lease is healthy even after the unleased threshold."""
    verdict = classify_run_liveness(
        _observation(
            status=GenerationRunStatus.RUNNING,
            created_at=NOW - dt.timedelta(hours=10),
            started_at=NOW - dt.timedelta(hours=10),
            lease_expires_at=NOW + dt.timedelta(seconds=1),
        ),
        POLICY,
        now=NOW,
    )
    assert verdict == RunLiveness(state=LivenessState.HEALTHY), verdict


def test_pinned_witness_per_reason() -> None:
    """Each stuck reason and reclaimable has a pinned total verdict witness."""
    witnesses = {
        StuckReason.PENDING_UNCLAIMED: classify_run_liveness(
            _observation(
                created_at=NOW - dt.timedelta(hours=4),
            ),
            POLICY,
            now=NOW,
        ),
        StuckReason.REVIEW_OVERDUE: classify_run_liveness(
            _observation(
                status=GenerationRunStatus.RUNNING,
                oldest_open_checkpoint_at=NOW - dt.timedelta(hours=72),
            ),
            POLICY,
            now=NOW,
        ),
        StuckReason.UNLEASED: classify_run_liveness(
            _observation(
                status=GenerationRunStatus.RUNNING,
                started_at=NOW - dt.timedelta(minutes=15),
            ),
            POLICY,
            now=NOW,
        ),
    }
    expected = {
        StuckReason.PENDING_UNCLAIMED: RunLiveness(
            state=LivenessState.STUCK,
            reason=StuckReason.PENDING_UNCLAIMED,
            since=NOW - dt.timedelta(hours=4),
        ),
        StuckReason.REVIEW_OVERDUE: RunLiveness(
            state=LivenessState.STUCK,
            reason=StuckReason.REVIEW_OVERDUE,
            since=NOW - dt.timedelta(hours=72),
        ),
        StuckReason.UNLEASED: RunLiveness(
            state=LivenessState.STUCK,
            reason=StuckReason.UNLEASED,
            since=NOW - dt.timedelta(minutes=15),
        ),
    }
    assert witnesses == expected, witnesses

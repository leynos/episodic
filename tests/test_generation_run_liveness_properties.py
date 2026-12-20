"""Property test for generation-run liveness classification (INV-TOTAL)."""

import datetime as dt
import typing as typ
import uuid

import hypothesis.strategies as st
from hypothesis import event, given, settings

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
NON_TERMINAL = (
    GenerationRunStatus.PENDING,
    GenerationRunStatus.RUNNING,
    GenerationRunStatus.PAUSED,
)


@st.composite
def _scenarios(draw: st.DrawFn) -> tuple[RunObservation, StuckRunPolicy, dt.datetime]:
    """Generate a non-terminal observation, policy, and instant."""
    now = BASE + dt.timedelta(seconds=draw(st.integers(0, 10_000_000)))
    created_at = now - dt.timedelta(seconds=draw(st.integers(-100_000, 1_000_000)))
    updated_at = created_at + dt.timedelta(seconds=draw(st.integers(0, 500_000)))
    started_at = draw(
        st.one_of(
            st.none(),
            st.builds(
                lambda seconds: now - dt.timedelta(seconds=seconds),
                st.integers(-100_000, 1_000_000),
            ),
        )
    )
    lease_expires_at = draw(
        st.one_of(
            st.none(),
            st.builds(
                lambda seconds: now + dt.timedelta(seconds=seconds),
                st.integers(-1_000_000, 1_000_000),
            ),
        )
    )
    checkpoint_at = draw(
        st.one_of(
            st.none(),
            st.builds(
                lambda seconds: now - dt.timedelta(seconds=seconds),
                st.integers(-100_000, 1_000_000),
            ),
        )
    )
    policy = StuckRunPolicy(
        pending_unclaimed_after=dt.timedelta(seconds=draw(st.integers(1, 1_000_000))),
        review_overdue_after=dt.timedelta(seconds=draw(st.integers(1, 1_000_000))),
        unleased_after=dt.timedelta(seconds=draw(st.integers(1, 1_000_000))),
        overdue_after=dt.timedelta(seconds=draw(st.integers(1, 1_000_000))),
    )
    observation = RunObservation(
        run_id=uuid.uuid7(),
        status=draw(st.sampled_from(NON_TERMINAL)),
        created_at=created_at,
        updated_at=updated_at,
        started_at=started_at,
        lease_expires_at=lease_expires_at,
        oldest_open_checkpoint_at=checkpoint_at,
    )
    return observation, policy, now


def _oracle_reclaimable(
    observation: RunObservation,
    policy: StuckRunPolicy,
    now: dt.datetime,
) -> RunLiveness | None:
    """Return the row-5 or row-6 verdict, or ``None`` for rows 7 and 8."""
    if observation.status is not GenerationRunStatus.RUNNING:
        return None
    lease = observation.lease_expires_at
    if lease is None:
        return None
    if lease <= now:
        return RunLiveness(
            state=LivenessState.RECLAIMABLE,
            since=lease,
            is_overdue=now - lease >= policy.overdue_after,
        )
    return RunLiveness(state=LivenessState.HEALTHY)


def _oracle_unleased_since(observation: RunObservation) -> dt.datetime:
    """Return the row-7 anchor from started, updated, or created."""
    if observation.started_at is not None:
        return observation.started_at
    updated = typ.cast("dt.datetime | None", observation.updated_at)
    return observation.created_at if updated is None else updated


def _oracle(
    observation: RunObservation,
    policy: StuckRunPolicy,
    now: dt.datetime,
) -> RunLiveness:
    """Handwritten Table 2 decision rule, independent of the implementation."""
    if observation.status is GenerationRunStatus.PENDING:
        return _oracle_pending(observation, policy, now)
    if observation.oldest_open_checkpoint_at is not None:
        return _oracle_review(observation, policy, now)
    runtime = _oracle_reclaimable(observation, policy, now)
    if runtime is not None:
        return runtime
    since = _oracle_unleased_since(observation)
    if now - since >= policy.unleased_after:
        return RunLiveness(
            state=LivenessState.STUCK,
            reason=StuckReason.UNLEASED,
            since=since,
        )
    return RunLiveness(state=LivenessState.HEALTHY)


def _oracle_pending(
    observation: RunObservation,
    policy: StuckRunPolicy,
    now: dt.datetime,
) -> RunLiveness:
    """Apply rows 1 and 2 of Table 2."""
    if now - observation.created_at >= policy.pending_unclaimed_after:
        return RunLiveness(
            state=LivenessState.STUCK,
            reason=StuckReason.PENDING_UNCLAIMED,
            since=observation.created_at,
        )
    return RunLiveness(state=LivenessState.HEALTHY)


def _oracle_review(
    observation: RunObservation,
    policy: StuckRunPolicy,
    now: dt.datetime,
) -> RunLiveness:
    """Apply rows 3 and 4 of Table 2."""
    opened_at = typ.cast("dt.datetime", observation.oldest_open_checkpoint_at)
    if now - opened_at >= policy.review_overdue_after:
        return RunLiveness(
            state=LivenessState.STUCK,
            reason=StuckReason.REVIEW_OVERDUE,
            since=opened_at,
        )
    return RunLiveness(state=LivenessState.HEALTHY)


@settings(max_examples=400, deadline=None)
@given(scenario=_scenarios())
def test_classification_is_total_and_matches_oracle(
    scenario: tuple[RunObservation, StuckRunPolicy, dt.datetime],
) -> None:
    """Every observation maps to exactly one verdict matching Table 2."""
    observation, policy, now = scenario
    verdict = classify_run_liveness(observation, policy, now=now)
    assert verdict == _oracle(observation, policy, now), verdict
    event(f"state={verdict.state.value}")
    if verdict.reason is not None:
        event(f"reason={verdict.reason.value}")
    assert is_reclaimable(observation, now=now) is (
        verdict.state is LivenessState.RECLAIMABLE
    ), is_reclaimable(observation, now=now)

"""Property tests for refresh backoff and scheduling invariants."""

import random
import typing as typ

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from episodic.cost.discovering_catalogue import BindingState
from episodic.cost.pricing_discovery_ports import BindingStatus
from episodic.cost.pricing_refresh_state import (
    BindingSchedule,
    RefreshContext,
    RefreshOutcome,
    RefreshPolicy,
    _jittered,
    _retry_delay,
    _transient_delay,
    advance_binding,
)
from tests.cost_pricing_refresher_support import (
    BOUND_SUBJECT,
    NOW,
    make_snapshot,
)

if typ.TYPE_CHECKING:
    import datetime as dt

_SNAPSHOT = make_snapshot(BOUND_SUBJECT, amount=1)
_OUTCOMES = (
    RefreshOutcome(success=True),
    RefreshOutcome(
        success=True,
        churn_blocked=True,
        category="churn_breaker",
        detail="limit reached",
    ),
    RefreshOutcome(success=False, transient=True, category="http_transient"),
    RefreshOutcome(success=False, transient=False, category="document_invalid"),
)
_INITIAL_STATUSES = (
    BindingStatus.WARMING,
    BindingStatus.FRESH,
    BindingStatus.STALE,
    BindingStatus.REFUSED,
)


@st.composite
def _policies(draw: st.DrawFn) -> RefreshPolicy:
    """Generate a valid policy with bounded integer-second timings."""
    refresh = float(draw(st.integers(min_value=1, max_value=86_400)))
    transient_initial = float(
        draw(st.integers(min_value=1, max_value=min(int(refresh), 3_600)))
    )
    retry_initial = float(draw(st.integers(min_value=1, max_value=900)))
    retry_max = float(draw(st.integers(min_value=int(retry_initial), max_value=3_600)))
    return RefreshPolicy(
        refresh_interval_seconds=refresh,
        start_delay_seconds=0.0,
        discovery_timeout_seconds=1.0,
        max_staleness_seconds=refresh,
        transient_initial_backoff_seconds=transient_initial,
        retry_initial_seconds=retry_initial,
        retry_max_seconds=retry_max,
    )


@st.composite
def _retry_cases(draw: st.DrawFn) -> tuple[RefreshPolicy, float]:
    """Generate a policy and a prior delay inside its retry bounds."""
    policy = draw(_policies())
    previous = float(
        draw(
            st.integers(
                min_value=int(policy.retry_initial_seconds),
                max_value=int(policy.retry_max_seconds),
            )
        )
    )
    return policy, previous


@st.composite
def _sequence_cases(
    draw: st.DrawFn,
) -> tuple[RefreshPolicy, int, list[int], bool, BindingStatus]:
    """Generate a policy, seed, outcome sequence, and initial binding state."""
    policy = draw(_policies())
    seed = draw(st.integers(min_value=0, max_value=2**63 - 1))
    kinds = draw(
        st.lists(st.integers(min_value=0, max_value=3), min_size=1, max_size=20)
    )
    has_revisions = draw(st.booleans())
    status = draw(st.sampled_from(_INITIAL_STATUSES))
    return policy, seed, kinds, has_revisions, status


def test_policy_rejects_transient_backoff_longer_than_refresh() -> None:
    """A transient backoff that exceeds the refresh interval is invalid."""
    with pytest.raises(ValueError, match="transient_initial_backoff_seconds"):
        RefreshPolicy(refresh_interval_seconds=10.0)


@settings(max_examples=150)
@given(policy=_policies(), extra=st.integers(min_value=0, max_value=64))
def test_transient_delay_stays_between_initial_and_refresh(
    policy: RefreshPolicy,
    extra: int,
) -> None:
    """Every positive streak stays within the initial and refresh bounds."""
    streak = extra + 1
    delay = _transient_delay(streak, policy)
    assert delay >= policy.transient_initial_backoff_seconds, (
        f"streak {streak} must not fall below the initial backoff"
    )
    assert delay <= policy.refresh_interval_seconds, (
        f"streak {streak} must not exceed the refresh interval"
    )


@settings(max_examples=150)
@given(policy=_policies(), extra=st.integers(min_value=0, max_value=64))
def test_transient_delay_is_non_decreasing_in_streak(
    policy: RefreshPolicy,
    extra: int,
) -> None:
    """Increasing a failure streak never shortens the transient backoff."""
    streak = extra + 1
    earlier = _transient_delay(streak, policy)
    later = _transient_delay(streak + 1, policy)
    assert later >= earlier, (
        f"streak {streak + 1} must not retry sooner than streak {streak}"
    )


@settings(max_examples=150)
@given(case=_retry_cases())
def test_retry_delay_stays_between_previous_and_cap(
    case: tuple[RefreshPolicy, float],
) -> None:
    """Retry doubles previous delays without passing the configured cap."""
    policy, previous = case
    assert _retry_delay(None, policy) == policy.retry_initial_seconds, (
        "the first retry must use the initial delay"
    )
    delay = _retry_delay(previous, policy)
    assert delay >= previous, "retry delay must not shrink below the previous delay"
    assert delay <= policy.retry_max_seconds, "retry delay must respect its cap"


@settings(max_examples=300)
@given(
    seconds=st.integers(min_value=1, max_value=100_000_000).map(float),
    seed=st.integers(min_value=0, max_value=2**63 - 1),
)
def test_jitter_stays_within_twenty_percent(seconds: float, seed: int) -> None:
    """Jitter perturbs a delay by at most plus or minus twenty percent."""
    rng = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Deterministic test jitter.
    jittered = _jittered(seconds, rng)
    assert seconds * 0.8 <= jittered, "jitter must not fall below minus twenty percent"
    assert jittered <= seconds * 1.2, "jitter must not exceed plus twenty percent"


def _initial_state(*, has_revisions: bool, status: BindingStatus) -> BindingState:
    """Build an initial binding state for an outcome sequence."""
    return BindingState(
        revisions=(_SNAPSHOT,) if has_revisions else (),
        status=status,
        last_success_at=(
            NOW if status in {BindingStatus.FRESH, BindingStatus.STALE} else None
        ),
        refused_since=NOW if status is BindingStatus.REFUSED else None,
        refusal_category=(
            "document_invalid" if status is BindingStatus.REFUSED else None
        ),
    )


def _apply_sequence(
    policy: RefreshPolicy,
    rng: random.Random,
    initial: BindingState,
    kinds: list[int],
) -> None:
    """Apply outcomes and assert revision preservation and future scheduling."""
    current = initial
    schedule = BindingSchedule()
    now: dt.datetime = NOW
    for kind in kinds:
        context = RefreshContext(now=now, policy=policy, rng=rng)
        updated, schedule = advance_binding(current, schedule, _OUTCOMES[kind], context)
        assert updated.revisions == current.revisions, (
            "scheduling must preserve every stored revision"
        )
        assert schedule.next_attempt_at is not None, (
            "every transition must schedule a next attempt"
        )
        assert schedule.next_attempt_at > now, (
            "every next attempt must be strictly in the future"
        )
        current = updated
        now = schedule.next_attempt_at


@settings(max_examples=100)
@given(case=_sequence_cases())
def test_advance_binding_preserves_revisions_and_schedules_future_attempts(
    case: tuple[RefreshPolicy, int, list[int], bool, BindingStatus],
) -> None:
    """Outcome sequences never drop revisions or schedule an attempt in the past."""
    policy, seed, kinds, has_revisions, status = case
    rng = random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Deterministic test jitter.
    initial = _initial_state(has_revisions=has_revisions, status=status)
    _apply_sequence(policy, rng, initial, kinds)

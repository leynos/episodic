"""Independent expectation oracle for refresh scheduling table tests."""

import dataclasses as dc
import datetime as dt
import typing as typ

from episodic.cost.discovering_catalogue import BindingState
from episodic.cost.pricing_discovery_ports import (
    BindingStatus,
    PricingDiscoveryRefusalError,
    PricingDocumentFetchRefusedError,
    PricingDocumentFetchTransientError,
    PricingLedgerUnavailableError,
    PricingSnapshotIntegrityError,
)
from episodic.cost.pricing_refresh_state import (
    BindingSchedule,
    RefreshOutcome,
    RefreshPolicy,
    classify_refresh_failure,
)
from tests.cost_pricing_refresh_test_support import (
    DISCOVERY_PERMANENT_CATEGORIES,
    FETCH_PERMANENT_CATEGORIES,
)
from tests.cost_pricing_refresher_support import NOW, seeded_rng

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.cost.pricing_snapshot import PricingSnapshot

_REFUSAL_STRIKES = 3

_POLICY = RefreshPolicy(
    refresh_interval_seconds=3600.0,
    start_delay_seconds=0.0,
    discovery_timeout_seconds=30.0,
)
_SEED = 17
_MICROSECOND = dt.timedelta(microseconds=1)
_OFFSETS = (("before", -_MICROSECOND), ("at", dt.timedelta()), ("after", _MICROSECOND))


@dc.dataclass(frozen=True, kw_only=True, slots=True)
class _OutcomeCase:
    """Named outcome and whether it succeeds or fails transiently."""

    key: str
    outcome: RefreshOutcome
    is_success: bool
    is_transient: bool


def _success_cases() -> list[_OutcomeCase]:
    """Return the success and churn-blocked outcome classes."""
    return [
        _OutcomeCase(
            key="success",
            outcome=RefreshOutcome(success=True),
            is_success=True,
            is_transient=False,
        ),
        _OutcomeCase(
            key="churn_breaker",
            outcome=RefreshOutcome(
                success=True,
                churn_blocked=True,
                category="churn_breaker",
                detail="limit reached",
            ),
            is_success=True,
            is_transient=False,
        ),
    ]


def _transient_cases() -> list[_OutcomeCase]:
    """Return every transient exception classification."""
    exceptions = (
        TimeoutError("deadline"),
        PricingDocumentFetchTransientError("slow", category="timeout"),
        PricingDocumentFetchTransientError("refused", category="connection"),
        PricingDocumentFetchTransientError("unavailable", category="http_transient"),
        PricingLedgerUnavailableError("database unavailable"),
    )
    cases: list[_OutcomeCase] = []
    for exc in exceptions:
        outcome = classify_refresh_failure(exc)
        if not outcome.transient:
            msg = "a transient exception must classify transient"
            raise AssertionError(msg)
        key = f"transient:{type(exc).__name__}:{outcome.category}"
        cases.append(
            _OutcomeCase(
                key=key,
                outcome=outcome,
                is_success=False,
                is_transient=True,
            )
        )
    return cases


def _permanent_case(
    key: str,
    exc: BaseException,
    message: str,
) -> _OutcomeCase:
    """Classify one permanent failure and wrap it as an outcome case."""
    outcome = classify_refresh_failure(exc)
    if outcome.transient:
        raise AssertionError(message)
    return _OutcomeCase(
        key=key,
        outcome=outcome,
        is_success=False,
        is_transient=False,
    )


def _category_permanent_cases(
    prefix: str,
    categories: cabc.Iterable[str],
    make_exception: cabc.Callable[[str], BaseException],
    message: str,
) -> list[_OutcomeCase]:
    """Return permanent classification cases for one category family."""
    return [
        _permanent_case(
            f"permanent:{prefix}:{category}",
            make_exception(category),
            message,
        )
        for category in categories
    ]


def _integrity_permanent_case() -> _OutcomeCase:
    """Return the ledger integrity failure classification case."""
    case = _permanent_case(
        "permanent:ledger_integrity",
        PricingSnapshotIntegrityError("tampered"),
        "ledger integrity failures must classify permanent",
    )
    if case.outcome.category != "ledger_integrity":
        msg = "integrity keeps its category"
        raise AssertionError(msg)
    return case


def _permanent_cases() -> list[_OutcomeCase]:
    """Return every permanent refusal and integrity classification."""
    discovery = _category_permanent_cases(
        "discovery",
        DISCOVERY_PERMANENT_CATEGORIES,
        lambda category: PricingDiscoveryRefusalError(
            category, f"detail {category}", retryable=False
        ),
        "permanent discovery must classify permanent",
    )
    fetch = _category_permanent_cases(
        "fetch",
        FETCH_PERMANENT_CATEGORIES,
        lambda category: PricingDocumentFetchRefusedError(
            f"detail {category}", category=category
        ),
        "permanent fetch must classify permanent",
    )
    return [*discovery, *fetch, _integrity_permanent_case()]


def _classified_cases() -> tuple[_OutcomeCase, ...]:
    """Build every success, transient, and permanent outcome class."""
    return (*_success_cases(), *_transient_cases(), *_permanent_cases())


def _prior_states(stored: PricingSnapshot) -> dict[str, BindingState]:
    """Build every prior state in the scheduling table."""
    return {
        "warming_empty": BindingState(),
        "warming_stored": BindingState(
            revisions=(stored,),
            status=BindingStatus.WARMING,
        ),
        "fresh": BindingState(
            revisions=(stored,),
            status=BindingStatus.FRESH,
            last_success_at=NOW - dt.timedelta(hours=1),
        ),
        "stale": BindingState(
            revisions=(stored,),
            status=BindingStatus.STALE,
            last_success_at=NOW - dt.timedelta(hours=2),
        ),
        "refused": BindingState(
            revisions=(stored,),
            status=BindingStatus.REFUSED,
            last_success_at=NOW - dt.timedelta(hours=3),
            refused_since=NOW - dt.timedelta(hours=1),
            refusal_category="http_refused",
            refusal_detail="previous refusal",
        ),
    }


def _jittered(seconds: float) -> float:
    """Return the deterministic delay expected from the fresh seeded RNG."""
    rng = seeded_rng(_SEED)
    return seconds * (1.0 + rng.uniform(-0.2, 0.2))


def _initial_schedule(prior: BindingState, streak: int) -> BindingSchedule:
    """Build the prior schedule with the requested permanent streak."""
    retry = 120.0 if prior.status is BindingStatus.REFUSED else None
    return BindingSchedule(
        permanent_streak=streak,
        retry_delay_seconds=retry,
    )


def _expected_success(prior: BindingState) -> tuple[BindingState, BindingSchedule]:
    """Return the state and schedule after a successful refresh."""
    updated = dc.replace(
        prior,
        status=BindingStatus.FRESH,
        last_success_at=NOW,
        refusal_category=None,
        refusal_detail=None,
        refused_since=None,
    )
    delay = _jittered(_POLICY.refresh_interval_seconds)
    return updated, BindingSchedule(next_attempt_at=NOW + dt.timedelta(seconds=delay))


def _expected_refused_outcome(
    prior: BindingState,
    case: _OutcomeCase,
    streak: int,
) -> tuple[BindingState, BindingSchedule]:
    """Return the state and schedule for a failure while already refused."""
    delay = min(_POLICY.retry_max_seconds, 240.0)
    updated = (
        prior
        if case.is_transient
        else dc.replace(
            prior,
            refusal_category=case.outcome.category,
            refusal_detail=case.outcome.detail,
        )
    )
    return updated, BindingSchedule(
        next_attempt_at=NOW + dt.timedelta(seconds=delay),
        permanent_streak=streak if case.is_transient else streak + 1,
        retry_delay_seconds=delay,
    )


def _expected_transient_outcome(
    prior: BindingState,
    schedule: BindingSchedule,
) -> tuple[BindingState, BindingSchedule]:
    """Return the state and schedule after a transient failure."""
    delay = _jittered(_POLICY.transient_initial_backoff_seconds)
    return dc.replace(prior, status=BindingStatus.STALE), BindingSchedule(
        next_attempt_at=NOW + dt.timedelta(seconds=delay),
        transient_streak=1,
        staleness_alerted=(
            schedule.staleness_alerted if prior.status is BindingStatus.STALE else False
        ),
    )


def _expected_permanent_refusal(
    prior: BindingState,
    case: _OutcomeCase,
    streak: int,
) -> tuple[BindingState, BindingSchedule]:
    """Return the state and schedule when a binding becomes refused."""
    updated = dc.replace(
        prior,
        status=BindingStatus.REFUSED,
        refused_since=NOW,
        refusal_category=case.outcome.category,
        refusal_detail=case.outcome.detail,
    )
    return updated, BindingSchedule(
        next_attempt_at=NOW + dt.timedelta(seconds=_POLICY.retry_initial_seconds),
        permanent_streak=streak + 1,
        retry_delay_seconds=_POLICY.retry_initial_seconds,
    )


def _expected_warming_retry(
    prior: BindingState,
    schedule: BindingSchedule,
    streak: int,
) -> tuple[BindingState, BindingSchedule]:
    """Return the state and schedule for a warming binding retry."""
    previous = schedule.retry_delay_seconds
    delay = (
        _POLICY.retry_initial_seconds
        if previous is None
        else min(_POLICY.retry_max_seconds, previous * 2.0)
    )
    return prior, BindingSchedule(
        next_attempt_at=NOW + dt.timedelta(seconds=delay),
        permanent_streak=streak + 1,
        retry_delay_seconds=delay,
    )


def _expected_published_retry(
    prior: BindingState,
    schedule: BindingSchedule,
    streak: int,
) -> tuple[BindingState, BindingSchedule]:
    """Return the state and schedule for a published binding retry."""
    return prior, BindingSchedule(
        next_attempt_at=NOW + dt.timedelta(seconds=_POLICY.retry_initial_seconds),
        permanent_streak=streak + 1,
        retry_delay_seconds=schedule.retry_delay_seconds,
        staleness_alerted=(
            schedule.staleness_alerted if prior.status is BindingStatus.STALE else False
        ),
    )


def _expected_transition(
    prior: BindingState,
    schedule: BindingSchedule,
    case: _OutcomeCase,
    streak: int,
) -> tuple[BindingState, BindingSchedule]:
    """Return the independently computed next state and schedule for one cell."""
    if case.is_success:
        return _expected_success(prior)
    if prior.status is BindingStatus.REFUSED:
        return _expected_refused_outcome(prior, case, streak)
    if case.is_transient:
        return _expected_transient_outcome(prior, schedule)
    if not prior.revisions or streak + 1 >= _REFUSAL_STRIKES:
        return _expected_permanent_refusal(prior, case, streak)
    if prior.status is BindingStatus.WARMING:
        return _expected_warming_retry(prior, schedule, streak)
    return _expected_published_retry(prior, schedule, streak)

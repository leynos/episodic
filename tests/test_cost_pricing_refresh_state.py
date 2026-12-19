"""Table tests for refresh failure classification and scheduling (OB-10)."""

import dataclasses as dc
import datetime as dt
import random
import typing as typ

import pytest

from episodic.cost.discovering_catalogue import (
    BindingState,
    DiscoveringPricingCatalogue,
    PricingCatalogueView,
)
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.pricing_discovery_ports import (
    BindingStatus,
    PricingDiscoveryPendingError,
    PricingDiscoveryRefusalError,
    PricingDiscoveryRefusedError,
    PricingDocumentFetchRefusedError,
    PricingDocumentFetchTransientError,
    PricingLedgerUnavailableError,
    PricingSnapshotIntegrityError,
)
from episodic.cost.pricing_refresh_state import (
    BindingSchedule,
    RefreshContext,
    RefreshOutcome,
    RefreshPolicy,
    advance_binding,
    classify_refresh_failure,
)
from tests.cost_pricing_refresh_test_support import (
    DISCOVERY_PERMANENT_CATEGORIES,
    FETCH_PERMANENT_CATEGORIES,
)
from tests.cost_pricing_refresher_support import (
    BOUND_SUBJECT,
    NOW,
    make_binding,
    make_snapshot,
)

if typ.TYPE_CHECKING:
    import pathlib

    from episodic.cost.pricing_snapshot import PricingSnapshot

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


def _classified_cases() -> tuple[_OutcomeCase, ...]:
    """Build every success, transient, and permanent outcome class."""
    cases = [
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
    transient_exceptions = (
        TimeoutError("deadline"),
        PricingDocumentFetchTransientError("slow", category="timeout"),
        PricingDocumentFetchTransientError("refused", category="connection"),
        PricingDocumentFetchTransientError("unavailable", category="http_transient"),
        PricingLedgerUnavailableError("database unavailable"),
    )
    for exc in transient_exceptions:
        outcome = classify_refresh_failure(exc)
        assert outcome.transient, "a transient exception must classify transient"
        key = f"transient:{type(exc).__name__}:{outcome.category}"
        cases.append(
            _OutcomeCase(
                key=key,
                outcome=outcome,
                is_success=False,
                is_transient=True,
            )
        )
    for category in DISCOVERY_PERMANENT_CATEGORIES:
        exc = PricingDiscoveryRefusalError(
            category, f"detail {category}", retryable=False
        )
        outcome = classify_refresh_failure(exc)
        assert not outcome.transient, (
            "a permanent discovery refusal must classify permanent"
        )
        cases.append(
            _OutcomeCase(
                key=f"permanent:discovery:{category}",
                outcome=outcome,
                is_success=False,
                is_transient=False,
            )
        )
    for category in FETCH_PERMANENT_CATEGORIES:
        exc = PricingDocumentFetchRefusedError(f"detail {category}", category=category)
        outcome = classify_refresh_failure(exc)
        assert not outcome.transient, (
            "a permanent fetch refusal must classify permanent"
        )
        cases.append(
            _OutcomeCase(
                key=f"permanent:fetch:{category}",
                outcome=outcome,
                is_success=False,
                is_transient=False,
            )
        )
    integrity = classify_refresh_failure(PricingSnapshotIntegrityError("tampered"))
    assert not integrity.transient, "ledger integrity failures must classify permanent"
    assert integrity.category == "ledger_integrity", "integrity keeps its category"
    cases.append(
        _OutcomeCase(
            key="permanent:ledger_integrity",
            outcome=integrity,
            is_success=False,
            is_transient=False,
        )
    )
    return tuple(cases)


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
    rng = random.Random(_SEED)  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Deterministic oracle.
    return seconds * (1.0 + rng.uniform(-0.2, 0.2))


def _initial_schedule(prior: BindingState, streak: int) -> BindingSchedule:
    """Build the prior schedule with the requested permanent streak."""
    retry = 120.0 if prior.status is BindingStatus.REFUSED else None
    return BindingSchedule(
        permanent_streak=streak,
        retry_delay_seconds=retry,
    )


def _expected_transition(
    prior: BindingState,
    schedule: BindingSchedule,
    case: _OutcomeCase,
    streak: int,
) -> tuple[BindingState, BindingSchedule]:
    """Return the independently computed next state and schedule for one cell."""
    if case.is_success:
        updated = dc.replace(
            prior,
            status=BindingStatus.FRESH,
            last_success_at=NOW,
            refusal_category=None,
            refusal_detail=None,
            refused_since=None,
        )
        delay = _jittered(_POLICY.refresh_interval_seconds)
        return updated, BindingSchedule(
            next_attempt_at=NOW + dt.timedelta(seconds=delay)
        )
    if prior.status is BindingStatus.REFUSED:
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
    if case.is_transient:
        delay = _jittered(_POLICY.transient_initial_backoff_seconds)
        return dc.replace(prior, status=BindingStatus.STALE), BindingSchedule(
            next_attempt_at=NOW + dt.timedelta(seconds=delay),
            transient_streak=1,
            staleness_alerted=(
                schedule.staleness_alerted
                if prior.status is BindingStatus.STALE
                else False
            ),
        )
    new_streak = streak + 1
    if not prior.revisions or new_streak >= 3:
        updated = dc.replace(
            prior,
            status=BindingStatus.REFUSED,
            refused_since=NOW,
            refusal_category=case.outcome.category,
            refusal_detail=case.outcome.detail,
        )
        return updated, BindingSchedule(
            next_attempt_at=NOW + dt.timedelta(seconds=_POLICY.retry_initial_seconds),
            permanent_streak=new_streak,
            retry_delay_seconds=_POLICY.retry_initial_seconds,
        )
    if prior.status is BindingStatus.WARMING:
        previous = schedule.retry_delay_seconds
        delay = (
            _POLICY.retry_initial_seconds
            if previous is None
            else min(_POLICY.retry_max_seconds, previous * 2.0)
        )
        return prior, BindingSchedule(
            next_attempt_at=NOW + dt.timedelta(seconds=delay),
            permanent_streak=new_streak,
            retry_delay_seconds=delay,
        )
    return prior, BindingSchedule(
        next_attempt_at=NOW + dt.timedelta(seconds=_POLICY.retry_initial_seconds),
        permanent_streak=new_streak,
        retry_delay_seconds=schedule.retry_delay_seconds,
        staleness_alerted=(
            schedule.staleness_alerted if prior.status is BindingStatus.STALE else False
        ),
    )


async def _resolution(
    catalogue: DiscoveringPricingCatalogue, instant: dt.datetime
) -> tuple[str, str]:
    """Return the resolution outcome kind and category or hash at *instant*."""
    try:
        selected = await catalogue.resolve(BOUND_SUBJECT, at=instant)
    except PricingDiscoveryRefusedError as exc:
        return "refused", exc.category
    except PricingDiscoveryPendingError as exc:
        return "pending", exc.category
    return "resolved", selected.content_hash


@pytest.mark.asyncio
# pylint: disable-next=too-many-locals  # Table test spans outcome, state, schedule, and resolution fixtures.
async def test_finite_scheduling_table_exercises_every_cell(  # ruff: ignore[too-many-locals]  # Table test spans outcome, state, schedule, and resolution fixtures.
    tmp_path: pathlib.Path,
) -> None:
    """Every outcome, prior state, streak, and resolution offset matches D9."""
    stored = make_snapshot(BOUND_SUBJECT, amount=1)
    binding = make_binding("pedante", BOUND_SUBJECT)
    catalogue = DiscoveringPricingCatalogue(
        FilePricingCatalogue(tmp_path, now=lambda: NOW),
        (binding,),
        now=lambda: NOW,
    )
    cases = _classified_cases()
    priors = _prior_states(stored)
    assert set(priors) == {
        "warming_empty",
        "warming_stored",
        "fresh",
        "stale",
        "refused",
    }, "the table must include every required prior state"
    seen: set[tuple[str, str, int, str]] = set()
    expected_cells = {
        (case.key, prior_name, streak, offset_name)
        for case in cases
        for prior_name in priors
        for streak in range(4)
        for offset_name, _ in _OFFSETS
    }
    generation = 0
    for case in cases:
        for prior_name, prior in priors.items():
            for streak in range(4):
                schedule = _initial_schedule(prior, streak)
                expected_state, expected_schedule = _expected_transition(
                    prior,
                    schedule,
                    case,
                    streak,
                )
                context = RefreshContext(
                    NOW,
                    _POLICY,
                    random.Random(_SEED),  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Deterministic jitter.
                )
                updated, next_schedule = advance_binding(
                    prior,
                    schedule,
                    case.outcome,
                    context,
                )
                assert updated == expected_state, (
                    f"{case.key}/{prior_name}/{streak} state"
                )
                assert next_schedule == expected_schedule, (
                    f"{case.key}/{prior_name}/{streak} schedule"
                )
                assert updated.revisions == prior.revisions, (
                    f"{case.key}/{prior_name}/{streak} must keep stored revisions"
                )
                generation += 1
                catalogue.install(
                    PricingCatalogueView(
                        {BOUND_SUBJECT: updated},
                        generation=generation,
                    )
                )
                base = updated.refused_since or NOW
                for offset_name, delta in _OFFSETS:
                    instant = base + delta
                    kind, detail = await _resolution(catalogue, instant)
                    refused_here = (
                        updated.status is BindingStatus.REFUSED
                        and updated.refused_since is not None
                        and instant >= updated.refused_since
                    )
                    if refused_here:
                        expected = ("refused", updated.refusal_category or "refused")
                    elif not updated.revisions:
                        expected = ("pending", updated.status.value)
                    else:
                        expected = ("resolved", stored.content_hash)
                    assert (kind, detail) == expected, (
                        f"{case.key}/{prior_name}/{streak}/{offset_name}: "
                        f"expected {expected}, got {(kind, detail)}"
                    )
                    seen.add((case.key, prior_name, streak, offset_name))
    assert seen == expected_cells, "every scheduling table cell must be exercised"

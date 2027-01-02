"""Table tests for refresh failure classification and scheduling (OB-10)."""

import dataclasses as dc
import datetime as dt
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
    PricingDiscoveryRefusedError,
)
from episodic.cost.pricing_refresh_state import (
    BindingSchedule,
    RefreshContext,
    RefreshOutcome,
    RefreshPolicy,
    advance_binding,
)
from tests.cost_pricing_refresh_state_support import (
    _OFFSETS,
    _POLICY,
    _SEED,
    _classified_cases,
    _expected_transition,
    _initial_schedule,
    _OutcomeCase,
    _prior_states,
)
from tests.cost_pricing_refresher_support import (
    BOUND_SUBJECT,
    NOW,
    make_binding,
    make_snapshot,
    seeded_rng,
)

if typ.TYPE_CHECKING:
    import pathlib

    from episodic.cost.pricing_snapshot import PricingSnapshot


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


def _expected_resolution(
    updated: BindingState,
    stored: PricingSnapshot,
    instant: dt.datetime,
) -> tuple[str, str]:
    """Return the resolution outcome expected for an installed state."""
    refused_here = (
        updated.status is BindingStatus.REFUSED
        and updated.refused_since is not None
        and instant >= updated.refused_since
    )
    if refused_here:
        return "refused", updated.refusal_category or "refused"
    if not updated.revisions:
        return "pending", updated.status.value
    return "resolved", stored.content_hash


@dc.dataclass(slots=True)
class _Exercise:
    """One scheduling-table cell and its shared fixture state."""

    case: _OutcomeCase
    prior_name: str
    prior: BindingState
    streak: int
    catalogue: DiscoveringPricingCatalogue
    generation: int
    stored: PricingSnapshot
    seen: set[tuple[str, str, int, str]]


def _assert_state_cell(cell: _Exercise) -> BindingState:
    """Assert one state cell and install it into the catalogue view."""
    case = cell.case
    prior = cell.prior
    prior_name = cell.prior_name
    streak = cell.streak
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
        seeded_rng(_SEED),
    )
    updated, next_schedule = advance_binding(prior, schedule, case.outcome, context)
    assert updated == expected_state, f"{case.key}/{prior_name}/{streak} state"
    assert next_schedule == expected_schedule, (
        f"{case.key}/{prior_name}/{streak} schedule"
    )
    assert updated.revisions == prior.revisions, (
        f"{case.key}/{prior_name}/{streak} must keep stored revisions"
    )
    cell.catalogue.install(
        PricingCatalogueView({BOUND_SUBJECT: updated}, generation=cell.generation)
    )
    return updated


async def _assert_resolution_cell(
    cell: _Exercise,
    updated: BindingState,
    offset_name: str,
    delta: dt.timedelta,
) -> None:
    """Assert one resolution offset for an installed state."""
    instant = (updated.refused_since or NOW) + delta
    kind, detail = await _resolution(cell.catalogue, instant)
    expected = _expected_resolution(updated, cell.stored, instant)
    assert (kind, detail) == expected, (
        f"{cell.case.key}/{cell.prior_name}/{cell.streak}/{offset_name}: "
        f"expected {expected}, got {(kind, detail)}"
    )


async def _exercise_cell(cell: _Exercise) -> None:
    """Exercise and record every resolution offset for one state cell."""
    updated = _assert_state_cell(cell)
    for offset_name, delta in _OFFSETS:
        await _assert_resolution_cell(cell, updated, offset_name, delta)
        cell.seen.add((cell.case.key, cell.prior_name, cell.streak, offset_name))


@pytest.mark.asyncio
async def test_finite_scheduling_table_exercises_every_cell(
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
                generation += 1
                await _exercise_cell(
                    _Exercise(
                        case=case,
                        prior_name=prior_name,
                        prior=prior,
                        streak=streak,
                        catalogue=catalogue,
                        generation=generation,
                        stored=stored,
                        seen=seen,
                    )
                )
    assert seen == expected_cells, "every scheduling table cell must be exercised"


def test_staleness_alert_flag_changes_only_through_advance_binding() -> None:
    """Staleness alert state is set by schedule transitions, not observers."""
    policy = RefreshPolicy(max_staleness_seconds=100.0)
    stale = BindingState(
        revisions=(make_snapshot(BOUND_SUBJECT, amount=1, retrieved_at=NOW),),
        status=BindingStatus.STALE,
        last_success_at=NOW - dt.timedelta(seconds=200),
    )
    schedule = BindingSchedule(next_attempt_at=NOW)

    updated, next_schedule = advance_binding(
        stale,
        schedule,
        RefreshOutcome(success=False, transient=True, category="http_transient"),
        RefreshContext(
            NOW,
            policy,
            seeded_rng(_SEED),
            started_at=NOW,
        ),
    )

    assert updated.status is BindingStatus.STALE, "a transient failure stays stale"
    assert schedule.staleness_alerted is False, "the prior schedule must not be mutated"
    assert next_schedule.staleness_alerted is True, (
        "advancing past the staleness limit must raise the alert flag"
    )

"""Differential property tests for effective-date pricing selection.

The oracle is a frozen copy of the selection algorithm `FilePricingCatalogue`
used before the rule moved into `episodic.cost.pricing_selection`: filter by
subject and effective instant, treat an unset instant as the earliest possible,
and take the maximum. The property also pins that a boundary instant equal to a
snapshot's `effective_from` selects that snapshot.
"""

import datetime as dt
import typing as typ

import hypothesis.strategies as st
import pytest
from hypothesis import event, example, given, settings

from episodic.cost.pricing_selection import select_effective_snapshot
from episodic.cost.pricing_snapshot import (
    MeteredRate,
    PricedService,
    PricingSnapshot,
    PricingSubject,
    UsageUnit,
)
from episodic.cost.primitives import CurrencyCode, PricingSourceKind

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_SUBJECT = PricingSubject(
    service_kind=PricedService.LLM,
    provider_name="openai",
    model="gpt-4o-mini",
    operation="chat_completions",
)
_OTHER_SUBJECT = PricingSubject(
    service_kind=PricedService.LLM,
    provider_name="anthropic",
    model="claude-haiku",
    operation="chat_completions",
)
_EARLIEST = dt.datetime.min.replace(tzinfo=dt.UTC)
_INSTANTS = tuple(
    dt.datetime(2026, month, day, tzinfo=dt.UTC)
    for month in (4, 5, 6)
    for day in (1, 10, 20)
)


def _snapshot(
    *,
    subject: PricingSubject,
    effective_from: dt.datetime | None,
) -> PricingSnapshot:
    """Build one deterministic snapshot for the generated selection case."""
    return PricingSnapshot(
        service_kind=subject.service_kind,
        provider_name=subject.provider_name,
        model=subject.model,
        operation=subject.operation,
        source_kind=PricingSourceKind.PROVIDER_RATE_CARD,
        currency=CurrencyCode("USD"),
        rates={"input_tokens": MeteredRate.reduced(15, 1_000_000, UsageUnit.TOKEN)},
        retrieved_at=dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
        effective_from=effective_from,
    )


def _oracle(
    cards: cabc.Iterable[PricingSnapshot],
    subject: PricingSubject,
    at: dt.datetime,
) -> PricingSnapshot | None:
    """Frozen copy of the pre-2.5.2 FilePricingCatalogue selection rule."""
    candidates = [
        card
        for card in cards
        if card.subject == subject
        and (card.effective_from if card.effective_from is not None else _EARLIEST)
        <= at
    ]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda card: (
            card.effective_from if card.effective_from is not None else _EARLIEST
        ),
    )


@st.composite
def _selection_cases(
    draw: st.DrawFn,
) -> tuple[tuple[PricingSnapshot, ...], dt.datetime]:
    """Generate unique effective dates for the subject plus an unrelated card."""
    dates = draw(
        st.lists(
            st.one_of(st.none(), st.sampled_from(_INSTANTS)),
            max_size=5,
            unique=True,
        ),
    )
    cards = tuple(
        _snapshot(subject=_SUBJECT, effective_from=effective_from)
        for effective_from in dates
    )
    if draw(st.booleans()):
        cards = (
            *cards,
            _snapshot(
                subject=_OTHER_SUBJECT,
                effective_from=draw(st.one_of(st.none(), st.sampled_from(_INSTANTS))),
            ),
        )
    at = draw(st.sampled_from(_INSTANTS))
    return cards, at


@pytest.mark.parametrize(
    ("effective_from", "at", "expected_event"),
    [
        (
            dt.datetime(2026, 5, 1, tzinfo=dt.UTC),
            dt.datetime(2026, 5, 1, tzinfo=dt.UTC),
            "boundary-equal",
        ),
        (
            dt.datetime(2026, 5, 1, tzinfo=dt.UTC),
            dt.datetime(2026, 5, 10, tzinfo=dt.UTC),
            "hit",
        ),
        (None, dt.datetime(2026, 5, 1, tzinfo=dt.UTC), "unset-winner"),
        (
            dt.datetime(2026, 6, 1, tzinfo=dt.UTC),
            dt.datetime(2026, 5, 1, tzinfo=dt.UTC),
            "miss",
        ),
    ],
)
def test_named_selection_cases_cover_each_outcome(
    effective_from: dt.datetime | None,
    at: dt.datetime,
    expected_event: str,
) -> None:
    """Each named case class occurs and matches the oracle."""
    card = _snapshot(subject=_SUBJECT, effective_from=effective_from)
    expected = _oracle((card,), _SUBJECT, at)
    if expected is None:
        with pytest.raises(LookupError):
            select_effective_snapshot((card,), _SUBJECT, at)
        return
    selected = select_effective_snapshot((card,), _SUBJECT, at)
    assert selected is expected, "named case must select the oracle's snapshot"
    actual_event = (
        "boundary-equal"
        if effective_from is not None and at == effective_from
        else "unset-winner"
        if effective_from is None
        else "hit"
    )
    assert actual_event == expected_event, (
        f"classification {actual_event!r} must match {expected_event!r}"
    )


@example(
    case=(
        (_snapshot(subject=_SUBJECT, effective_from=_INSTANTS[0]),),
        _INSTANTS[0],
    ),
)
@example(
    case=(
        (_snapshot(subject=_SUBJECT, effective_from=None),),
        _INSTANTS[0],
    ),
)
@example(
    case=(
        (_snapshot(subject=_SUBJECT, effective_from=_INSTANTS[-1]),),
        _INSTANTS[0],
    ),
)
@given(case=_selection_cases())
@settings(max_examples=150, deadline=None)
def test_selection_matches_the_frozen_algorithm(
    case: tuple[tuple[PricingSnapshot, ...], dt.datetime],
) -> None:
    """Selection agrees with the frozen pre-extraction algorithm."""
    cards, at = case
    expected = _oracle(cards, _SUBJECT, at)
    if expected is None:
        event("miss")
        with pytest.raises(LookupError):
            select_effective_snapshot(cards, _SUBJECT, at)
        return
    selected = select_effective_snapshot(cards, _SUBJECT, at)
    assert selected is expected, (
        "selection chose "
        f"{selected.effective_from} instead of {expected.effective_from}"
    )
    if expected.effective_from is None:
        event("unset-winner")
    elif expected.effective_from == at:
        event("boundary-equal")
    else:
        event("hit")
    assert selected.effective_from == expected.effective_from, (
        "selected snapshot must carry the oracle's effective instant"
    )


def test_boundary_mutation_would_fail() -> None:
    """Using ``<`` instead of ``<=`` would miss a snapshot effective at the instant."""
    instant = dt.datetime(2026, 5, 1, tzinfo=dt.UTC)
    card = _snapshot(subject=_SUBJECT, effective_from=instant)

    assert select_effective_snapshot((card,), _SUBJECT, instant) is card, (
        "a snapshot effective at the query instant must be selected"
    )
    mutant_candidates = [
        candidate
        for candidate in (card,)
        if candidate.effective_from is not None and candidate.effective_from < instant
    ]
    assert mutant_candidates == [], "the strict-< mutation must find no candidate"

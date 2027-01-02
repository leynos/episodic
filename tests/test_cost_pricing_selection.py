"""Unit tests for shared pricing catalogue selection helpers."""

import datetime as dt

import pytest

from episodic.cost.pricing_selection import (
    find_ambiguous_pair,
    next_revision,
    select_effective_snapshot,
)
from episodic.cost.pricing_snapshot import (
    MeteredRate,
    PricedService,
    PricingSnapshot,
    PricingSubject,
    UsageUnit,
)
from episodic.cost.primitives import CurrencyCode, PricingSourceKind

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


def _snapshot(
    *,
    subject: PricingSubject = _SUBJECT,
    effective_from: dt.datetime | None = None,
    retrieved_at: dt.datetime = dt.datetime(2026, 5, 1, tzinfo=dt.UTC),
    amount: int = 15,
) -> PricingSnapshot:
    """Build a valid rate-card snapshot for selection tests."""
    return PricingSnapshot(
        service_kind=subject.service_kind,
        provider_name=subject.provider_name,
        model=subject.model,
        operation=subject.operation,
        source_kind=PricingSourceKind.PROVIDER_RATE_CARD,
        currency=CurrencyCode("USD"),
        rates={"input_tokens": MeteredRate.reduced(amount, 1_000_000, UsageUnit.TOKEN)},
        retrieved_at=retrieved_at,
        effective_from=effective_from,
    )


def test_effective_snapshot_at_the_boundary_is_selected() -> None:
    """A snapshot effective exactly at the instant is already effective."""
    instant = dt.datetime(2026, 5, 1, tzinfo=dt.UTC)
    snapshot = _snapshot(effective_from=instant)

    selected = select_effective_snapshot((snapshot,), _SUBJECT, instant)

    assert selected is snapshot, "snapshot effective at the query instant must win"


def test_unset_effective_from_applies_to_the_earliest_instant() -> None:
    """A snapshot without an effective instant prices every instant."""
    snapshot = _snapshot()
    earliest = dt.datetime(1, 1, 2, tzinfo=dt.UTC)

    assert select_effective_snapshot((snapshot,), _SUBJECT, earliest) is snapshot, (
        "unset effective_from must apply to the earliest instant"
    )


def test_later_effective_snapshot_wins() -> None:
    """The greatest effective instant not after the query wins."""
    old = _snapshot(
        effective_from=dt.datetime(2026, 5, 1, tzinfo=dt.UTC),
        amount=10,
    )
    new = _snapshot(
        effective_from=dt.datetime(2026, 5, 15, tzinfo=dt.UTC),
        amount=20,
    )

    selected = select_effective_snapshot(
        (old, new),
        _SUBJECT,
        dt.datetime(2026, 6, 1, tzinfo=dt.UTC),
    )

    assert selected is new, "the later effective snapshot must win"


def test_missing_subject_raises_lookup_error() -> None:
    """No applicable snapshot raises a LookupError naming the subject."""
    with pytest.raises(LookupError, match="No pricing snapshot found for llm/openai"):
        select_effective_snapshot((), _SUBJECT, dt.datetime(2026, 5, 1, tzinfo=dt.UTC))


def test_naive_instant_is_rejected() -> None:
    """A naive instant cannot be ordered against effective dates."""
    naive = dt.datetime(2026, 5, 1)  # ruff: ignore[call-datetime-without-tzinfo]  # Naive on purpose.
    with pytest.raises(ValueError, match="timezone"):
        select_effective_snapshot((), _SUBJECT, naive)


def test_find_ambiguous_pair_returns_the_first_conflict() -> None:
    """Two labels sharing subject and effective instant are reported in order."""
    instant = dt.datetime(2026, 5, 1, tzinfo=dt.UTC)
    first = _snapshot(effective_from=instant)
    second = _snapshot(effective_from=instant)
    unrelated = _snapshot(subject=_OTHER_SUBJECT, effective_from=instant)

    pair = find_ambiguous_pair(
        (
            ("a.yaml", first),
            ("b.yaml", unrelated),
            ("c.yaml", second),
        ),
    )

    assert pair == ("a.yaml", "c.yaml"), "the first conflicting pair must win"


def test_find_ambiguous_pair_returns_none_when_unique() -> None:
    """Distinct subjects or effective instants are not ambiguous."""
    instant = dt.datetime(2026, 5, 1, tzinfo=dt.UTC)
    pair = find_ambiguous_pair((
        ("a.yaml", _snapshot(effective_from=instant)),
        ("b.yaml", _snapshot(effective_from=None)),
        ("c.yaml", _snapshot(subject=_OTHER_SUBJECT, effective_from=instant)),
    ))

    assert pair is None, "distinct subjects and effective instants must not conflict"


def test_stale_fetch_cannot_displace_a_newer_revision() -> None:
    """A candidate fetched before the latest effective revision is ignored."""
    later = dt.datetime(2026, 5, 2, tzinfo=dt.UTC)
    earlier = dt.datetime(2026, 5, 1, tzinfo=dt.UTC)
    latest = _snapshot(
        effective_from=later,
        retrieved_at=later,
        amount=2,
    )
    stale = _snapshot(
        effective_from=None,
        retrieved_at=earlier,
        amount=1,
    )

    assert next_revision(latest, stale) is None, (
        "a delayed older fetch must not become the current revision"
    )


def test_later_fetch_returning_old_content_still_records() -> None:
    """A fresh fetch of older content after a newer revision records anew."""
    first = _snapshot(retrieved_at=dt.datetime(2026, 5, 1, tzinfo=dt.UTC))
    assert first.effective_from is None, "the first revision is undated"
    later = dt.datetime(2026, 5, 2, tzinfo=dt.UTC)
    latest = next_revision(
        first,
        _snapshot(retrieved_at=later, amount=2),
    )
    assert latest is not None, "a changed later revision must record"
    reverted = next_revision(
        latest,
        _snapshot(retrieved_at=dt.datetime(2026, 5, 3, tzinfo=dt.UTC), amount=15),
    )
    assert reverted is not None, "a fresh return to older content must record"
    assert reverted.effective_from == dt.datetime(2026, 5, 3, tzinfo=dt.UTC), (
        "the fresh return uses its later fetch instant"
    )

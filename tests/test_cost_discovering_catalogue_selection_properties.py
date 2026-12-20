"""OB-8 differential properties through DiscoveringPricingCatalogue.resolve."""

import asyncio
import datetime as dt
import pathlib
import tempfile
import typing as typ

import hypothesis.strategies as st
import pytest
from hypothesis import event, example, given, settings

from episodic.cost.discovering_catalogue import (
    BindingState,
    DiscoveringPricingCatalogue,
    PricingCatalogueView,
)
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.pricing_discovery_ports import (
    EvaluatorPricingBinding,
    SlaOperationBinding,
)
from episodic.cost.pricing_snapshot import (
    MeteredRate,
    PricedService,
    PricingSnapshot,
    PricingSubject,
    SourceDocument,
    UsageUnit,
)
from episodic.cost.primitives import CurrencyCode, PricingSourceKind

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_RATE_SUBJECT = PricingSubject(
    service_kind=PricedService.LLM,
    provider_name="openai",
    model="gpt-4o-mini",
    operation="chat_completions",
)
_BOUND_SUBJECT = PricingSubject(
    service_kind=PricedService.HELPER_SERVICE,
    provider_name="pedante-service",
    model="default",
    operation="evaluate",
)
_EARLIEST = dt.datetime.min.replace(tzinfo=dt.UTC)
_RETRIEVED = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
_INSTANTS = tuple(
    dt.datetime(2026, month, day, tzinfo=dt.UTC)
    for month in (4, 5, 6)
    for day in (1, 10, 20)
)


def _oracle(
    snapshots: cabc.Iterable[PricingSnapshot],
    subject: PricingSubject,
    at: dt.datetime,
) -> PricingSnapshot | None:
    """Frozen copy of the pre-2.5.2 FilePricingCatalogue selection rule."""
    candidates = [
        snapshot
        for snapshot in snapshots
        if snapshot.subject == subject
        and (
            snapshot.effective_from
            if snapshot.effective_from is not None
            else _EARLIEST
        )
        <= at
    ]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda snapshot: (
            snapshot.effective_from
            if snapshot.effective_from is not None
            else _EARLIEST
        ),
    )


def _bound_snapshot(
    *,
    effective_from: dt.datetime | None,
    amount: int = 1,
) -> PricingSnapshot:
    """Build one installed revision snapshot for the bound subject."""
    return PricingSnapshot(
        service_kind=_BOUND_SUBJECT.service_kind,
        provider_name=_BOUND_SUBJECT.provider_name,
        model=_BOUND_SUBJECT.model,
        operation=_BOUND_SUBJECT.operation,
        source_kind=PricingSourceKind.SLA4OAI_PLAN,
        currency=CurrencyCode("USD"),
        rates={"requests": MeteredRate.reduced(amount, 1, UsageUnit.REQUEST)},
        retrieved_at=_RETRIEVED,
        effective_from=effective_from,
        source_document=SourceDocument(
            media_type="application/yaml",
            content="plans: {}\n",
        ),
    )


def _binding(name: str, subject: PricingSubject) -> EvaluatorPricingBinding:
    """Build one evaluator binding for *subject*."""
    return EvaluatorPricingBinding(
        name=name,
        openapi_uri=f"https://{name}.example/openapi.json",
        allowed_origins=frozenset({f"https://{name}.example:443"}),
        plan="metered",
        subject=subject,
        sla_operation=SlaOperationBinding(path="/evaluate", method="post"),
    )


def _unrelated_subject(index: int) -> PricingSubject:
    """Build one unrelated evaluator subject for the configured bindings."""
    return PricingSubject(
        service_kind=PricedService.HELPER_SERVICE,
        provider_name=f"other-service-{index}",
        model="default",
        operation="evaluate",
    )


def _card_text(
    *,
    effective_from: dt.datetime | None,
    amount_minor: int,
) -> str:
    """Render one schema-version-1 rate-card YAML document."""
    lines = [
        "schema_version: 1",
        "service_kind: llm",
        "provider_name: openai",
        "model: gpt-4o-mini",
        "operation: chat_completions",
        "source_kind: provider_rate_card",
        "currency: USD",
        "rates:",
        (
            f"  input_tokens: {{amount_minor: {amount_minor}, "
            "per_units: 1000000, unit: token}"
        ),
        f'retrieved_at: "{_RETRIEVED:%Y-%m-%dT%H:%M:%SZ}"',
    ]
    if effective_from is not None:
        lines.append(f'effective_from: "{effective_from:%Y-%m-%dT%H:%M:%SZ}"')
    lines.append("")
    return "\n".join(lines)


# pylint: disable-next=too-many-arguments  # Each argument is one oracle input.
def _assert_matches_oracle(
    catalogue: DiscoveringPricingCatalogue,
    subject: PricingSubject,
    candidates: tuple[PricingSnapshot, ...],
    at: dt.datetime,
    *,
    label: str,
) -> None:
    """Resolve through the catalogue and classify its oracle outcome."""
    expected = _oracle(candidates, subject, at)
    if expected is None:
        event(f"{label}:miss")
        with pytest.raises(LookupError):
            asyncio.run(catalogue.resolve(subject, at=at))
        return
    selected = asyncio.run(catalogue.resolve(subject, at=at))
    assert selected is expected, (
        f"{label} selected {selected.effective_from} instead of "
        f"{expected.effective_from}"
    )
    if expected.effective_from is None:
        event(f"{label}:unset-winner")
    elif expected.effective_from == at:
        event(f"{label}:boundary-equal")
    else:
        event(f"{label}:hit")


def _write_cards(
    cards_path: pathlib.Path,
    card_dates: tuple[dt.datetime | None, ...],
) -> None:
    """Write generated rate-card files for the case."""
    for index, effective_from in enumerate(card_dates):
        (cards_path / f"card-{index}.yaml").write_text(
            _card_text(effective_from=effective_from, amount_minor=15 + index),
            encoding="utf-8",
        )


def _scenario(
    cards_path: pathlib.Path,
    revision_dates: tuple[dt.datetime | None, ...],
    unrelated_count: int,
    at: dt.datetime,
) -> tuple[
    DiscoveringPricingCatalogue,
    tuple[PricingSnapshot, ...],
    tuple[PricingSnapshot, ...],
]:
    """Build the catalogue, installed revisions, and loaded card candidates."""
    rate_cards = FilePricingCatalogue(cards_path, now=lambda: at)
    bindings = (
        _binding("pedante", _BOUND_SUBJECT),
        *(
            _binding(f"other-{index}", _unrelated_subject(index))
            for index in range(unrelated_count)
        ),
    )
    catalogue = DiscoveringPricingCatalogue(rate_cards, bindings, now=lambda: at)
    revisions = tuple(
        _bound_snapshot(effective_from=date, amount=index + 1)
        for index, date in enumerate(revision_dates)
    )
    states = {binding.subject: BindingState() for binding in bindings}
    states[_BOUND_SUBJECT] = BindingState(revisions=revisions)
    catalogue.install(PricingCatalogueView(states, generation=1))
    card_candidates = tuple(
        snapshot
        for snapshot in rate_cards.loaded_snapshots()
        if snapshot.subject == _RATE_SUBJECT
    )
    return catalogue, revisions, card_candidates


def _run_case(
    case: tuple[
        tuple[dt.datetime | None, ...],
        tuple[dt.datetime | None, ...],
        int,
        dt.datetime,
    ],
) -> None:
    """Run one generated case against both resolving paths."""
    card_dates, revision_dates, unrelated_count, at = case
    with tempfile.TemporaryDirectory(prefix="episodic-ob8-") as directory:
        cards_path = pathlib.Path(directory)
        _write_cards(cards_path, card_dates)
        catalogue, revisions, card_candidates = _scenario(
            cards_path, revision_dates, unrelated_count, at
        )
        _assert_matches_oracle(
            catalogue,
            _RATE_SUBJECT,
            card_candidates,
            at,
            label="cards",
        )
        _assert_matches_oracle(
            catalogue,
            _BOUND_SUBJECT,
            revisions,
            at,
            label="bound",
        )


@st.composite
def _selection_cases(
    draw: st.DrawFn,
) -> tuple[
    tuple[dt.datetime | None, ...],
    tuple[dt.datetime | None, ...],
    int,
    dt.datetime,
]:
    """Generate card dates, bound revision dates, bindings, and an instant."""
    dates = st.one_of(st.none(), st.sampled_from(_INSTANTS))
    return (
        tuple(
            draw(
                st.lists(
                    dates,
                    max_size=4,
                    unique=True,
                )
            )
        ),
        tuple(
            draw(
                st.lists(
                    dates,
                    max_size=4,
                    unique=True,
                )
            )
        ),
        draw(st.integers(min_value=1, max_value=2)),
        draw(st.sampled_from(_INSTANTS)),
    )


_HIT_CASE = ((_INSTANTS[0],), (_INSTANTS[0],), 1, _INSTANTS[1])
_BOUNDARY_CASE = ((_INSTANTS[0],), (_INSTANTS[0],), 1, _INSTANTS[0])
_MISS_CASE = ((_INSTANTS[-1],), (_INSTANTS[-1],), 1, _INSTANTS[0])
_UNSET_CASE = ((None,), (None,), 1, _INSTANTS[0])


@example(case=_HIT_CASE)
@example(case=_BOUNDARY_CASE)
@example(case=_MISS_CASE)
@example(case=_UNSET_CASE)
@given(case=_selection_cases())
@settings(max_examples=120, deadline=None)
def test_discovering_resolution_matches_the_frozen_algorithm(
    case: tuple[
        tuple[dt.datetime | None, ...],
        tuple[dt.datetime | None, ...],
        int,
        dt.datetime,
    ],
) -> None:
    """Both delegated cards and installed revisions follow the frozen oracle."""
    _run_case(case)


def test_discovering_boundary_mutation_would_fail() -> None:
    """A strict-< selection mutation would miss a boundary-effective revision."""
    instant = _INSTANTS[0]
    revision = _bound_snapshot(effective_from=instant)
    with tempfile.TemporaryDirectory(prefix="episodic-ob8-mutant-") as directory:
        catalogue = DiscoveringPricingCatalogue(
            FilePricingCatalogue(pathlib.Path(directory), now=lambda: instant),
            (_binding("pedante", _BOUND_SUBJECT),),
            now=lambda: instant,
        )
        catalogue.install(
            PricingCatalogueView(
                {
                    _BOUND_SUBJECT: BindingState(revisions=(revision,)),
                },
                generation=1,
            )
        )
        assert asyncio.run(catalogue.resolve(_BOUND_SUBJECT, at=instant)) is revision, (
            "a revision effective exactly at the instant must win"
        )
    mutant_candidates = [
        candidate
        for candidate in (revision,)
        if candidate.effective_from is not None and candidate.effective_from < instant
    ]
    assert mutant_candidates == [], "the strict-< mutation must find no candidate"

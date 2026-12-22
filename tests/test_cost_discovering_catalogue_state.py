"""Discovering catalogue state, purity, conflict, and view installation."""

import asyncio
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
    EvaluatorPricingBinding,
    PricingBindingConflictError,
    PricingDiscoveryPendingError,
    PricingDiscoveryRefusedError,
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
    import pathlib

_NOW = dt.datetime(2026, 6, 4, tzinfo=dt.UTC)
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


def _binding(subject: PricingSubject = _BOUND_SUBJECT) -> EvaluatorPricingBinding:
    """Build one evaluator pricing binding for the given subject."""
    return EvaluatorPricingBinding(
        name="pedante",
        openapi_uri="https://pedante.internal.example/openapi.json",
        allowed_origins=frozenset({"https://pedante.internal.example"}),
        plan="metered",
        subject=subject,
        sla_operation=SlaOperationBinding(path="/evaluations", method="post"),
    )


def _snapshot(
    subject: PricingSubject,
    *,
    amount: int = 1,
    effective_from: dt.datetime | None = None,
    retrieved_at: dt.datetime = _NOW,
) -> PricingSnapshot:
    """Build one snapshot for the subject."""
    return PricingSnapshot(
        service_kind=subject.service_kind,
        provider_name=subject.provider_name,
        model=subject.model,
        operation=subject.operation,
        source_kind=PricingSourceKind.SLA4OAI_PLAN,
        currency=CurrencyCode("USD"),
        rates={"requests": MeteredRate.reduced(amount, 1, UsageUnit.REQUEST)},
        retrieved_at=retrieved_at,
        effective_from=effective_from,
        source_document=SourceDocument(
            media_type="application/yaml",
            content="plans: {}\n",
        ),
    )


@pytest.fixture
def card_directory(tmp_path: pathlib.Path) -> pathlib.Path:
    """Write one valid rate card for the LLM subject."""
    (tmp_path / "openai.yaml").write_text(
        "\n".join((
            "schema_version: 1",
            "service_kind: llm",
            "provider_name: openai",
            "model: gpt-4o-mini",
            "operation: chat_completions",
            "source_kind: provider_rate_card",
            "currency: USD",
            "rates:",
            "  input_tokens: {amount_minor: 15, per_units: 1000000, unit: token}",
            'retrieved_at: "2026-06-01T00:00:00Z"',
            'effective_from: "2026-06-01T00:00:00Z"',
            "",
        )),
        encoding="utf-8",
    )
    return tmp_path


def _remove_directory(directory: pathlib.Path) -> None:
    """Delete every file in *directory*, then the directory itself."""
    for path in directory.iterdir():
        path.unlink()
    directory.rmdir()


def _catalogue(
    card_directory: pathlib.Path,
    bindings: tuple[EvaluatorPricingBinding, ...] = (),
) -> DiscoveringPricingCatalogue:
    """Build a discovering catalogue over rate cards and bindings."""
    return DiscoveringPricingCatalogue(
        FilePricingCatalogue(card_directory, now=lambda: _NOW),
        bindings,
        now=lambda: _NOW,
    )


@pytest.mark.asyncio
async def test_unbound_subject_resolves_from_rate_cards(
    card_directory: pathlib.Path,
) -> None:
    """A subject not owned by a binding delegates to the rate cards."""
    catalogue = _catalogue(card_directory, (_binding(),))

    snapshot = await catalogue.resolve(_RATE_SUBJECT)

    assert snapshot.provider_name == "openai", (
        "unbound subject must resolve the rate-card snapshot"
    )


@pytest.mark.asyncio
async def test_bound_subject_without_revisions_is_pending(
    card_directory: pathlib.Path,
) -> None:
    """A warming binding without stored revisions cannot price yet."""
    catalogue = _catalogue(card_directory, (_binding(),))

    with pytest.raises(PricingDiscoveryPendingError, match="pedante"):
        await catalogue.resolve(_BOUND_SUBJECT)


@pytest.mark.asyncio
async def test_refused_binding_refuses_only_from_refused_since(
    card_directory: pathlib.Path,
) -> None:
    """Earlier calls keep their stored price; later instants are refused."""
    catalogue = _catalogue(card_directory, (_binding(),))
    stored = _snapshot(_BOUND_SUBJECT, amount=1)
    refused_at = dt.datetime(2026, 6, 3, tzinfo=dt.UTC)
    catalogue.install(
        PricingCatalogueView(
            {
                _BOUND_SUBJECT: BindingState(
                    revisions=(stored,),
                    status=BindingStatus.REFUSED,
                    refused_since=refused_at,
                    refusal_category="custom_pricing",
                )
            },
            generation=1,
        )
    )

    earlier = await catalogue.resolve(
        _BOUND_SUBJECT,
        at=dt.datetime(2026, 6, 2, tzinfo=dt.UTC),
    )
    assert earlier is stored, "an instant before refused_since keeps the stored price"

    with pytest.raises(
        PricingDiscoveryRefusedError,
        match="pedante",
    ) as refusal:
        await catalogue.resolve(_BOUND_SUBJECT, at=refused_at)
    assert refusal.value.category == "custom_pricing", (
        "refusal must carry the stored category"
    )
    assert "custom pricing" in str(refusal.value), (
        "refusal message must name the category"
    )


def test_conflicting_bindings_fail_construction(
    card_directory: pathlib.Path,
) -> None:
    """Two bindings claiming one subject fail start-up."""
    with pytest.raises(PricingBindingConflictError, match="pedante"):
        _catalogue(card_directory, (_binding(), _binding()))


def test_binding_conflicting_with_a_rate_card_fails_construction(
    card_directory: pathlib.Path,
) -> None:
    """A binding subject also priced by a loaded rate card fails start-up."""
    with pytest.raises(PricingBindingConflictError, match="rate card"):
        _catalogue(card_directory, (_binding(_RATE_SUBJECT),))


def _bound_view(
    *,
    amount: int,
    generation: int,
) -> tuple[PricingCatalogueView, PricingSnapshot]:
    """Build one bound-subject view and the snapshot it serves."""
    snapshot = _snapshot(_BOUND_SUBJECT, amount=amount)
    view = PricingCatalogueView(
        {_BOUND_SUBJECT: BindingState(revisions=(snapshot,))},
        generation=generation,
    )
    return view, snapshot


@pytest.mark.asyncio
async def test_install_ignores_an_older_generation(
    card_directory: pathlib.Path,
) -> None:
    """An older view never replaces a newer one."""
    catalogue = _catalogue(card_directory, (_binding(),))
    newer, newer_snapshot = _bound_view(amount=2, generation=3)
    older, _ = _bound_view(amount=1, generation=2)

    catalogue.install(newer)
    catalogue.install(older)

    resolved = await catalogue.resolve(_BOUND_SUBJECT)
    assert resolved is newer_snapshot, "a lower generation must not replace the view"


@pytest.mark.asyncio
async def test_install_replaces_an_equal_generation_view(
    card_directory: pathlib.Path,
) -> None:
    """An equal-generation view intentionally replaces the current view."""
    catalogue = _catalogue(card_directory, (_binding(),))
    first, _ = _bound_view(amount=1, generation=2)
    replacement, replacement_snapshot = _bound_view(amount=2, generation=2)

    catalogue.install(first)
    catalogue.install(replacement)

    resolved = await catalogue.resolve(_BOUND_SUBJECT)
    assert resolved is replacement_snapshot, (
        "an equal generation must replace the installed view"
    )


@pytest.mark.asyncio
async def test_resolution_survives_card_directory_removal(
    card_directory: pathlib.Path,
) -> None:
    """Resolution reads only loaded state, never the card directory again."""
    catalogue = _catalogue(card_directory, (_binding(),))
    bound_snapshot = _snapshot(_BOUND_SUBJECT, amount=1)
    catalogue.install(
        PricingCatalogueView(
            {_BOUND_SUBJECT: BindingState(revisions=(bound_snapshot,))},
            generation=1,
        )
    )
    await asyncio.to_thread(_remove_directory, card_directory)

    rate_snapshot = await catalogue.resolve(_RATE_SUBJECT)
    bound = await catalogue.resolve(_BOUND_SUBJECT)

    assert rate_snapshot.provider_name == "openai", (
        "rate-card resolution must survive directory removal"
    )
    assert bound is bound_snapshot, "bound resolution must read only the installed view"


def test_install_rejects_a_mismatched_subject_set(
    card_directory: pathlib.Path,
) -> None:
    """A view whose subject set differs from the bindings is rejected."""
    catalogue = _catalogue(card_directory, (_binding(),))
    wrong = PricingCatalogueView({_RATE_SUBJECT: BindingState()}, generation=1)

    with pytest.raises(ValueError, match="configured bindings"):
        catalogue.install(wrong)

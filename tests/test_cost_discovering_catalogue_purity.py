"""OB-12 negative-seam test: resolution never touches wired I/O collaborators."""

import asyncio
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
from episodic.cost.pricing_discovery import Sla4OaiPricingSource
from episodic.cost.pricing_discovery_ports import (
    EvaluatorPricingBinding,
    SlaOperationBinding,
)
from episodic.cost.pricing_refresh_state import RefreshPolicy
from episodic.cost.pricing_refresher import (
    PricingDiscoveryRefresher,
    RefreshRuntime,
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
from tests.cost_pricing_refresher_support import no_sleep
from tests.generation_run_launcher_observation_support import RecordingMetrics

if typ.TYPE_CHECKING:
    import contextlib
    import pathlib

    from episodic.cost.pricing_discovery_ports import (
        FetchPolicy,
        PricingDocument,
        StoredRevision,
        SubjectRevisions,
    )
    from episodic.cost.pricing_snapshot_ports import SnapshotEnsureOutcome

_NOW = dt.datetime(2026, 6, 4, tzinfo=dt.UTC)
_CARD_SUBJECT = PricingSubject(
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


def _card_directory(root: pathlib.Path) -> pathlib.Path:
    """Write one valid rate card and return its directory."""
    root.mkdir()
    (root / "openai.yaml").write_text(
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
    return root


def _binding() -> EvaluatorPricingBinding:
    """Build one configured evaluator binding."""
    return EvaluatorPricingBinding(
        name="pedante",
        openapi_uri="https://pedante.internal.example/openapi.json",
        allowed_origins=frozenset({"https://pedante.internal.example"}),
        plan="metered",
        subject=_BOUND_SUBJECT,
        sla_operation=SlaOperationBinding(path="/evaluations", method="post"),
    )


def _bound_snapshot() -> PricingSnapshot:
    """Build one installed revision for the bound subject."""
    return PricingSnapshot(
        service_kind=_BOUND_SUBJECT.service_kind,
        provider_name=_BOUND_SUBJECT.provider_name,
        model=_BOUND_SUBJECT.model,
        operation=_BOUND_SUBJECT.operation,
        source_kind=PricingSourceKind.SLA4OAI_PLAN,
        currency=CurrencyCode("USD"),
        rates={"requests": MeteredRate.reduced(1, 1, UsageUnit.REQUEST)},
        retrieved_at=_NOW,
        effective_from=_NOW,
        source_document=SourceDocument(
            media_type="application/yaml",
            content="plans: {}\n",
        ),
    )


class _RaisingLedger:
    """Ledger fake that records and raises on every port call."""

    def __init__(self) -> None:
        """Start with an empty call log."""
        self.calls: list[str] = []

    async def revisions(
        self,
        subject: PricingSubject,
    ) -> tuple[StoredRevision, ...]:
        """Record and refuse a revision read."""
        del subject
        self.calls.append("revisions")
        msg = "ledger must not be called during resolution"
        raise AssertionError(msg)

    def subject_revisions(
        self,
        subject: PricingSubject,
    ) -> contextlib.AbstractAsyncContextManager[SubjectRevisions]:
        """Record and refuse a subject revision session."""
        del subject
        self.calls.append("subject_revisions")
        msg = "ledger must not be called during resolution"
        raise AssertionError(msg)

    async def archive(self, snapshot: PricingSnapshot) -> SnapshotEnsureOutcome:
        """Record and refuse archival."""
        del snapshot
        self.calls.append("archive")
        msg = "ledger must not be called during resolution"
        raise AssertionError(msg)


class _RaisingFetcher:
    """Fetcher fake that records and raises on every document fetch."""

    def __init__(self) -> None:
        """Start with an empty call log."""
        self.calls: list[str] = []

    async def fetch(self, uri: str, *, policy: FetchPolicy) -> PricingDocument:
        """Record and refuse a fetch."""
        del policy
        self.calls.append(uri)
        msg = "fetcher must not be called during resolution"
        raise AssertionError(msg)


def _remove_directory(directory: pathlib.Path) -> None:
    """Delete every file in *directory*, then the directory itself."""
    for path in directory.iterdir():
        path.unlink()
    directory.rmdir()


@pytest.mark.asyncio
async def test_resolution_never_calls_wired_ledger_or_fetcher(
    tmp_path: pathlib.Path,
) -> None:
    """A catalogue resolves every installed subject after cards vanish."""
    cards = _card_directory(tmp_path / "cards")
    binding = _binding()
    ledger = _RaisingLedger()
    fetcher = _RaisingFetcher()
    catalogue = DiscoveringPricingCatalogue(
        FilePricingCatalogue(cards, now=lambda: _NOW),
        (binding,),
        now=lambda: _NOW,
    )
    bound = _bound_snapshot()
    catalogue.install(
        PricingCatalogueView(
            {_BOUND_SUBJECT: BindingState(revisions=(bound,))},
            generation=1,
        )
    )
    refresher = PricingDiscoveryRefresher(
        catalogue,
        (Sla4OaiPricingSource(binding, fetcher),),
        ledger,
        runtime=RefreshRuntime(
            policy=RefreshPolicy(),
            metrics=RecordingMetrics(),
            clock=lambda: _NOW,
            sleep=no_sleep,
            rng=random.Random(1),  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Test RNG.
        ),
    )
    await asyncio.to_thread(_remove_directory, cards)

    rate_snapshot = await catalogue.resolve(_CARD_SUBJECT)
    resolved_bound = await catalogue.resolve(_BOUND_SUBJECT, at=_NOW)

    assert rate_snapshot.provider_name == "openai", (
        "rate-card resolution must survive directory removal"
    )
    assert resolved_bound is bound, "bound resolution must read the installed view"
    assert refresher._cache._ledger is ledger, (
        "the raising ledger fake must be the wired instance"
    )
    source = refresher._sources["pedante"]
    assert source._fetcher is fetcher, (
        "the raising fetcher fake must be the wired instance"
    )
    assert not ledger.calls, "resolution must never call the wired ledger"
    assert not fetcher.calls, "resolution must never call the wired fetcher"

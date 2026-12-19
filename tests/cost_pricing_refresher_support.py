"""Shared fakes and builders for pricing refresher tests."""

import asyncio
import contextlib
import datetime as dt
import typing as typ

from episodic.cost.discovering_catalogue import DiscoveringPricingCatalogue
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.pricing_discovery_ports import (
    EvaluatorPricingBinding,
    SlaOperationBinding,
    StoredRevision,
)
from episodic.cost.pricing_refresher import PricingDiscoveryRefresher, RefreshPolicy
from episodic.cost.pricing_snapshot import (
    MeteredRate,
    PricedService,
    PricingSnapshot,
    PricingSubject,
    SourceDocument,
    UsageUnit,
)
from episodic.cost.pricing_snapshot_ports import SnapshotEnsureOutcome
from episodic.cost.primitives import CurrencyCode, PricingSourceKind
from tests.generation_run_launcher_observation_support import RecordingMetrics

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib
    import random

    from episodic.cost.pricing_discovery import Sla4OaiPricingSource

NOW = dt.datetime(2026, 6, 4, tzinfo=dt.UTC)
BOUND_SUBJECT = PricingSubject(
    service_kind=PricedService.HELPER_SERVICE,
    provider_name="pedante-service",
    model="default",
    operation="evaluate",
)
SECOND_SUBJECT = PricingSubject(
    service_kind=PricedService.HELPER_SERVICE,
    provider_name="chrono-service",
    model="default",
    operation="evaluate",
)


def make_binding(name: str, subject: PricingSubject) -> EvaluatorPricingBinding:
    """Build one evaluator binding for a distinct subject."""
    return EvaluatorPricingBinding(
        name=name,
        openapi_uri="https://example.test/openapi.json",
        allowed_origins=frozenset({"https://example.test:443"}),
        plan="metered",
        subject=subject,
        sla_operation=SlaOperationBinding(path="/evaluate", method="post"),
    )


# pylint: disable-next=too-many-arguments  # Independent fixture knobs for snapshot variants.
def make_snapshot(
    subject: PricingSubject,
    *,
    amount: int = 1,
    effective_from: dt.datetime | None = None,
    retrieved_at: dt.datetime = NOW,
) -> PricingSnapshot:
    """Build one discovered snapshot for a binding subject."""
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
        source_metadata={"openapi_uri": "https://example.test/openapi.json"},
        source_document=SourceDocument(
            media_type="application/yaml",
            content="plans: {}\n",
        ),
    )


def _selection_key(
    snapshot: PricingSnapshot,
) -> tuple[bool, dt.datetime, dt.datetime, str]:
    """Order fake revisions like the ledger adapter's selection order."""
    return (
        snapshot.effective_from is not None,
        snapshot.effective_from or dt.datetime.min.replace(tzinfo=dt.UTC),
        snapshot.retrieved_at,
        snapshot.content_hash,
    )


class _FakeSubjectRevisions:
    """Subject revision operations bound to one fake advisory lock."""

    def __init__(self, ledger: FakeLedger, subject: PricingSubject) -> None:
        """Store the ledger and subject whose revisions are accessed."""
        self._ledger = ledger
        self._subject = subject

    async def latest(self) -> PricingSnapshot | None:
        """Return the latest stored revision for the subject."""
        await asyncio.sleep(0)
        revisions = self._ledger.revisions_by_subject.get(self._subject, ())
        if not revisions:
            return None
        return max(revisions, key=lambda item: _selection_key(item.snapshot)).snapshot

    async def record(self, snapshot: PricingSnapshot) -> PricingSnapshot:
        """Store one revision and return it."""
        await asyncio.sleep(0)
        if self._ledger.record_error is not None:
            raise self._ledger.record_error
        recorded_at = self._ledger.next_recorded_at()
        existing = self._ledger.revisions_by_subject.setdefault(self._subject, ())
        self._ledger.revisions_by_subject[self._subject] = (
            *existing,
            StoredRevision(snapshot=snapshot, recorded_at=recorded_at),
        )
        self._ledger.recorded.append(snapshot)
        return snapshot


class FakeLedger:
    """Revision ledger fake recording calls and simulating failures."""

    def __init__(
        self,
        revisions: dict[PricingSubject, tuple[StoredRevision, ...]] | None = None,
    ) -> None:
        """Configure optional stored revisions per subject."""
        self.revisions_by_subject = dict(revisions or {})
        self.revision_calls: list[tuple[PricingSubject, dt.datetime | None]] = []
        self.archived: list[PricingSnapshot] = []
        self.recorded: list[PricingSnapshot] = []
        self.open_calls = 0
        self.max_open_calls = 0
        self.fail_archive: set[str] = set()
        self.archive_error: Exception | None = None
        self.record_error: Exception | None = None
        self.subject_error: Exception | None = None
        self._record_counter = 1

    def next_recorded_at(self) -> dt.datetime:
        """Return a strictly increasing recorded instant for test rows."""
        instant = NOW + dt.timedelta(microseconds=self._record_counter)
        self._record_counter += 1
        return instant

    @contextlib.asynccontextmanager
    async def subject_revisions(
        self,
        subject: PricingSubject,
    ) -> cabc.AsyncGenerator[_FakeSubjectRevisions]:
        """Open one serialized fake revision session."""
        self.open_calls += 1
        self.max_open_calls = max(self.max_open_calls, self.open_calls)
        try:
            await asyncio.sleep(0)
            if self.subject_error is not None:
                raise self.subject_error
            yield _FakeSubjectRevisions(self, subject)
        finally:
            self.open_calls -= 1

    async def revisions(
        self,
        subject: PricingSubject,
        *,
        recorded_after: dt.datetime | None = None,
    ) -> tuple[StoredRevision, ...]:
        """Return stored revisions for the subject, recording the call."""
        self.open_calls += 1
        self.max_open_calls = max(self.max_open_calls, self.open_calls)
        try:
            await asyncio.sleep(0)
            self.revision_calls.append((subject, recorded_after))
            return tuple(
                revision
                for revision in self.revisions_by_subject.get(subject, ())
                if recorded_after is None or revision.recorded_at > recorded_after
            )
        finally:
            self.open_calls -= 1

    async def archive(self, snapshot: PricingSnapshot) -> SnapshotEnsureOutcome:
        """Archive one snapshot, recording the call."""
        self.open_calls += 1
        self.max_open_calls = max(self.max_open_calls, self.open_calls)
        try:
            await asyncio.sleep(0)
            if snapshot.content_hash in self.fail_archive:
                msg = "archive refused snapshot"
                raise ValueError(msg)
            if self.archive_error is not None:
                raise self.archive_error
            if snapshot in self.archived:
                return SnapshotEnsureOutcome.REUSED
            self.archived.append(snapshot)
            return SnapshotEnsureOutcome.PERSISTED
        finally:
            self.open_calls -= 1


async def no_sleep(_: float) -> None:
    """Yield without waiting for scheduler timing tests."""
    await asyncio.sleep(0)


# pylint: disable-next=too-many-arguments  # Independent fixture knobs for refresher variants.
def build_refresher(  # ruff: ignore[too-many-arguments]  # Independent fixture knobs for refresher variants.
    directory: pathlib.Path,
    ledger: FakeLedger,
    *,
    bindings: tuple[EvaluatorPricingBinding, ...] = (),
    sources: tuple[Sla4OaiPricingSource, ...] = (),
    metrics: RecordingMetrics | None = None,
    policy: RefreshPolicy | None = None,
    rng: random.Random | None = None,
) -> PricingDiscoveryRefresher:
    """Build a refresher around a temporary card directory and fake ledger."""
    import random

    catalogue = DiscoveringPricingCatalogue(
        FilePricingCatalogue(directory, now=lambda: NOW),
        bindings,
        now=lambda: NOW,
    )
    return PricingDiscoveryRefresher(
        catalogue,
        sources,
        ledger,
        policy=RefreshPolicy() if policy is None else policy,
        metrics=metrics if metrics is not None else RecordingMetrics(),
        clock=lambda: NOW,
        sleep=no_sleep,
        rng=(
            random.Random(1234)  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Deterministic test jitter.
            if rng is None
            else rng
        ),
    )


def write_cards(directory: pathlib.Path) -> None:
    """Write two valid rate cards into the directory."""
    (directory / "openai.yaml").write_text(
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
    (directory / "anthropic.yaml").write_text(
        "\n".join((
            "schema_version: 1",
            "service_kind: llm",
            "provider_name: anthropic",
            "model: claude-haiku",
            "operation: chat_completions",
            "source_kind: provider_rate_card",
            "currency: USD",
            "rates:",
            "  input_tokens: {amount_minor: 8, per_units: 1000000, unit: token}",
            'retrieved_at: "2026-06-01T00:00:00Z"',
            'effective_from: "2026-06-01T00:00:00Z"',
            "",
        )),
        encoding="utf-8",
    )

"""Shared fakes and builders for pricing refresher tests."""

import asyncio
import contextlib
import dataclasses as dc
import datetime as dt
import random
import typing as typ

from episodic.cost.discovering_catalogue import DiscoveringPricingCatalogue
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.pricing_discovery_observation import (
    PricingDiscoveryObservation,
)
from episodic.cost.pricing_discovery_ports import (
    EvaluatorPricingBinding,
    SlaOperationBinding,
    StoredRevision,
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
from episodic.cost.pricing_snapshot_ports import SnapshotEnsureOutcome
from episodic.cost.primitives import CurrencyCode, PricingSourceKind
from episodic.observability import NoopTracer, PerfCounterClock
from tests.generation_run_launcher_observation_support import RecordingMetrics

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib

    from episodic.cost.pricing_discovery import Sla4OaiPricingSource
    from episodic.cost.pricing_discovery_observation import RefreshObserver
    from episodic.cost.pricing_refresh_archival import RateCardArchive
    from episodic.observability import MonotonicClockPort, TracerPort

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

    async def count_recent(self, since: dt.datetime) -> int:
        """Count stored effective revisions after *since* inside the lock."""
        await asyncio.sleep(0)
        self._ledger.count_recent_calls.append((self._subject, since))
        if self._ledger.count_error is not None:
            raise self._ledger.count_error
        return self._ledger.count_recent_for(self._subject, since)

    async def record(self, snapshot: PricingSnapshot) -> PricingSnapshot:
        """Store one revision and return it."""
        await asyncio.sleep(0)
        if self._ledger.record_error is not None:
            raise self._ledger.record_error
        recorded_at = self._ledger.next_recorded_at()
        existing = self._ledger.revisions_by_subject.setdefault(self._subject, ())
        updated = (*existing, StoredRevision(snapshot, recorded_at))
        self._ledger.revisions_by_subject[self._subject] = updated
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
        self.revision_calls: list[PricingSubject] = []
        self.count_recent_calls: list[tuple[PricingSubject, dt.datetime]] = []
        self.archived: list[PricingSnapshot] = []
        self.archive_attempts: list[PricingSnapshot] = []
        self.recorded: list[PricingSnapshot] = []
        self.open_calls = 0
        self.max_open_calls = 0
        self.fail_archive: set[str] = set()
        self.archive_error: Exception | None = None
        self.revision_errors: dict[PricingSubject, Exception] = {}
        self.record_error: Exception | None = None
        self.subject_error: Exception | None = None
        self.count_error: Exception | None = None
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
    ) -> tuple[StoredRevision, ...]:
        """Return every stored revision for the subject, recording the call."""
        self.open_calls += 1
        self.max_open_calls = max(self.max_open_calls, self.open_calls)
        try:
            await asyncio.sleep(0)
            self.revision_calls.append(subject)
            error = self.revision_errors.get(subject)
            if error is not None:
                raise error
            return tuple(self.revisions_by_subject.get(subject, ()))
        finally:
            self.open_calls -= 1

    def count_recent_for(
        self,
        subject: PricingSubject,
        since: dt.datetime,
    ) -> int:
        """Return the stored effective revisions after *since*."""
        return sum(
            1
            for revision in self.revisions_by_subject.get(subject, ())
            if revision.snapshot.effective_from is not None
            and revision.snapshot.effective_from > since
        )

    async def archive(self, snapshot: PricingSnapshot) -> SnapshotEnsureOutcome:
        """Archive one snapshot, recording the call."""
        self.open_calls += 1
        self.max_open_calls = max(self.max_open_calls, self.open_calls)
        try:
            await asyncio.sleep(0)
            self.archive_attempts.append(snapshot)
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


def seeded_rng(seed: int) -> random.Random:
    """Return a deterministic pseudo-random generator for jitter tests."""
    return random.Random(seed)  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Deterministic test jitter.


class ScriptedSource:
    """Discovery source driven by mutable amounts, failures, and a block gate."""

    def __init__(
        self,
        binding: EvaluatorPricingBinding,
        *,
        clock: cabc.Callable[[], dt.datetime],
        amount: int = 1,
        failures: tuple[BaseException, ...] = (),
    ) -> None:
        """Store the binding, clock, initial amount, and queued failures."""
        self.binding = binding
        self.calls = 0
        self.amount = amount
        self.entered = asyncio.Event()
        self.failures = list(failures)
        self._clock = clock
        self._blocked = False

    def block(self) -> None:
        """Make discovery wait forever so cancellation can be tested."""
        self._blocked = True

    def publish(self, amount: int) -> None:
        """Publish a new per-request amount for later discoveries."""
        self.amount = amount

    async def discover(self, *, timeout_seconds: float) -> PricingSnapshot:
        """Return the current snapshot or raise the next queued failure."""
        del timeout_seconds
        self.calls += 1
        if self._blocked:
            self.entered.set()
            await asyncio.Event().wait()
        if self.failures:
            raise self.failures.pop(0)
        return make_snapshot(
            self.binding.subject,
            amount=self.amount,
            retrieved_at=self._clock(),
        )


def force_refresher_due(refresher: PricingDiscoveryRefresher) -> None:
    """Make every configured binding due now without clearing other state."""
    for name, schedule in tuple(refresher._schedules.items()):
        refresher._schedules[name] = dc.replace(schedule, next_attempt_at=None)


@dc.dataclass(frozen=True, slots=True)
class RefresherOptions:
    """Optional fixture knobs for constructing a test refresher."""

    bindings: tuple[EvaluatorPricingBinding, ...] = ()
    sources: tuple[Sla4OaiPricingSource | ScriptedSource, ...] = ()
    metrics: RecordingMetrics | None = None
    policy: RefreshPolicy | None = None
    rng: random.Random | None = None
    clock: cabc.Callable[[], dt.datetime] | None = None
    tracer: TracerPort | None = None
    monotonic_clock: MonotonicClockPort | None = None
    observer: RefreshObserver | None = None
    archiver: RateCardArchive | None = None


def build_refresher(
    directory: pathlib.Path,
    ledger: FakeLedger,
    *,
    options: RefresherOptions | None = None,
) -> PricingDiscoveryRefresher:
    """Build a refresher around a temporary card directory and fake ledger."""
    opts = RefresherOptions() if options is None else options
    active_clock = (lambda: NOW) if opts.clock is None else opts.clock
    active_rng = seeded_rng(1234) if opts.rng is None else opts.rng
    catalogue = DiscoveringPricingCatalogue(
        FilePricingCatalogue(directory, now=active_clock),
        opts.bindings,
        now=active_clock,
    )
    active_metrics = opts.metrics if opts.metrics is not None else RecordingMetrics()
    observation = PricingDiscoveryObservation(
        tracer=opts.tracer if opts.tracer is not None else NoopTracer(),
        metrics=active_metrics,
        monotonic_clock=(
            opts.monotonic_clock
            if opts.monotonic_clock is not None
            else PerfCounterClock()
        ),
    )
    return PricingDiscoveryRefresher(
        catalogue,
        typ.cast("tuple[Sla4OaiPricingSource, ...]", opts.sources),
        ledger,
        runtime=RefreshRuntime(
            policy=RefreshPolicy() if opts.policy is None else opts.policy,
            metrics=active_metrics,
            clock=active_clock,
            sleep=no_sleep,
            rng=active_rng,
            observation=observation,
            observer=opts.observer,
            archiver=opts.archiver,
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

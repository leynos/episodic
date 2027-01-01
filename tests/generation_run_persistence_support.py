"""Support fakes for generation-run persistence component tests."""

import dataclasses as dc
import datetime as dt
import typing as typ
import uuid

from episodic.canonical.domain import (
    CanonicalEpisode,
    EpisodeTeiUpdate,
    GenerationEvent,
    GenerationRun,
    GenerationRunStatus,
)
from episodic.canonical.domain_enums import ApprovalState, EpisodeStatus
from episodic.canonical.generation_quality import QaStatus, QualityMode
from episodic.cost.ports import BillingPeriodKey, CostLedgerEntryId
from episodic.cost.recorder import ResolvedProviderPricing
from episodic.generation.launcher_persistence import (
    GenerationRunPersistence,
    PersistenceContext,
)
from episodic.generation.launcher_support import ClaimedRun, ClaimToken
from tests.generation_run_launcher_support import draft_result, valid_tei

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.canonical.generation_run_ports import GenerationRunStatusUpdate
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.cost.pricing_snapshot import PricingSnapshot
    from episodic.cost.recorder import CostProviderOperation, ProviderCallRecord
    from episodic.generation.draft_script import DraftScriptResult

NOW = dt.datetime(2026, 9, 1, 9, 30, tzinfo=dt.UTC)
RUN_ID = uuid.UUID("00000000-0000-0000-0000-000000000911")
EPISODE_ID = uuid.UUID("00000000-0000-0000-0000-000000000912")
SERIES_ID = uuid.UUID("00000000-0000-0000-0000-000000000913")


def clock() -> dt.datetime:
    """Return the frozen persistence timestamp."""
    return NOW


def running_run() -> GenerationRun:
    """Return a running generation run owned by the persistence component."""
    return GenerationRun(
        id=RUN_ID,
        episode_id=EPISODE_ID,
        source_bundle_id=uuid.UUID("00000000-0000-0000-0000-000000000914"),
        actor="editor@example.test",
        status=GenerationRunStatus.RUNNING,
        current_node="draft",
        budget_snapshot={},
        configuration={},
        created_at=NOW,
        updated_at=NOW,
        started_at=NOW,
        ended_at=None,
        error_message=None,
        quality_mode=QualityMode.DRAFT_WITHOUT_QA,
        qa_status=QaStatus.SKIPPED,
        skip_qa_rationale="Vertical slice draft.",
    )


def episode() -> CanonicalEpisode:
    """Return the episode a persisted run belongs to."""
    return CanonicalEpisode(
        id=EPISODE_ID,
        series_profile_id=SERIES_ID,
        tei_header_id=uuid.UUID("00000000-0000-0000-0000-000000000915"),
        title="Bridgewater Futures",
        tei_xml="<TEI/>",
        status=EpisodeStatus.DRAFT,
        approval_state=ApprovalState.DRAFT,
        created_at=NOW,
        updated_at=NOW,
        tei_revision=3,
    )


def claimed_run_value() -> ClaimedRun:
    """Return a claimed run carrying the pre-persistence episode revision."""
    run = running_run()
    return ClaimedRun(
        run=run,
        episode=episode(),
        sources=(),
        presenter_profiles=(),
        token=ClaimToken(run.id, proof=uuid.uuid4()),
    )


def result() -> DraftScriptResult:
    """Return a generated draft result with valid TEI."""
    return draft_result(valid_tei())


@dc.dataclass(slots=True)
class RecordingEpisodes:
    """Episode repository fake recording the revision-guarded TEI update."""

    episode: CanonicalEpisode
    updates: list[tuple[uuid.UUID, EpisodeTeiUpdate]] = dc.field(default_factory=list)

    async def update(
        self,
        episode_id: uuid.UUID,
        *,
        update: EpisodeTeiUpdate,
    ) -> CanonicalEpisode:
        """Record the TEI update and return the incremented episode."""
        self.updates.append((episode_id, update))
        return dc.replace(
            self.episode,
            tei_xml=update.tei_xml,
            qa_status=update.qa_status,
            last_generation_run_id=update.last_generation_run_id,
            tei_revision=update.expected_revision + 1,
            tei_content_hash="sha256:persisted",
        )


@dc.dataclass(slots=True)
class RecordingGenerationRuns:
    """Generation-run repository fake recording events and status updates."""

    events: list[tuple[uuid.UUID, str, dict[str, object], dt.datetime]] = dc.field(
        default_factory=list
    )
    status_updates: list[tuple[uuid.UUID, GenerationRunStatusUpdate]] = dc.field(
        default_factory=list
    )
    replayed: list[uuid.UUID] = dc.field(default_factory=list)
    status_error: Exception | None = None

    async def replay_suspended_usage(self, run_id: uuid.UUID) -> int:
        """Record one replay request and report that nothing was replayed.

        Parameters
        ----------
        run_id : uuid.UUID
            Identifier of the run whose suspended spool rows were replayed.

        Returns
        -------
        int
            Always zero; the fake records the request without replaying.
        """
        self.replayed.append(run_id)
        return 0

    async def append_event(
        self,
        run_id: uuid.UUID,
        *,
        kind: str,
        payload: cabc.Mapping[str, object],
        occurred_at: dt.datetime,
    ) -> object:
        """Record one appended event."""
        self.events.append((run_id, kind, dict(payload), occurred_at))
        return object()

    async def list_events(
        self,
        run_id: uuid.UUID,
        *,
        after_seq: int | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[GenerationEvent, ...]:
        """Return recorded events for one run with simple pagination.

        Parameters
        ----------
        run_id : uuid.UUID
            Identifier of the run whose events are requested.
        after_seq : int | None, optional
            Return only events whose sequence number exceeds this value.
        limit : int, optional
            Maximum number of events returned.
        offset : int, optional
            Number of matching events skipped before returning results.

        Returns
        -------
        tuple[GenerationEvent, ...]
            Recorded events for the run, ordered by sequence number.
        """
        run_events = [event for event in self.events if event[0] == run_id]
        events = tuple(
            GenerationEvent(
                id=uuid.uuid4(),
                generation_run_id=run_id,
                seq=seq,
                kind=kind,
                payload=payload,
                created_at=occurred_at,
                occurred_at=occurred_at,
            )
            for seq, (_run_id, kind, payload, occurred_at) in enumerate(run_events, 1)
        )
        if after_seq is not None:
            events = tuple(event for event in events if event.seq > after_seq)
        return events[offset : offset + limit]

    @staticmethod
    async def lock_mutable_run(run_id: uuid.UUID) -> object:
        """Report that no run is stored to lock.

        Parameters
        ----------
        run_id : uuid.UUID
            Identifier of the run whose preservation lock was requested.

        Raises
        ------
        RunNotFound
            Always, because the fake stores no runs to lock.
        """
        from episodic.canonical.generation_run_errors import RunNotFound

        raise RunNotFound(run_id)

    async def update_run_status(
        self,
        run_id: uuid.UUID,
        *,
        update: GenerationRunStatusUpdate,
    ) -> object:
        """Record the status update, or raise the configured repository error."""
        if self.status_error is not None:
            raise self.status_error
        self.status_updates.append((run_id, update))
        return object()


class RecordingUnitOfWork:
    """Unit-of-work fake exposing only the ports the persistence path writes."""

    def __init__(
        self,
        *,
        generation_runs: RecordingGenerationRuns,
        episodes: RecordingEpisodes,
    ) -> None:
        """Bind the repository fakes used by one write."""
        self.generation_runs = generation_runs
        self.episodes = episodes
        self.commits = 0
        self.rollbacks = 0

    async def __aenter__(self) -> typ.Self:
        """Enter the fake transaction."""
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Exit the fake transaction without suppressing exceptions."""
        del exc_info

    async def commit(self) -> None:
        """Record one commit."""
        self.commits += 1

    async def rollback(self) -> None:
        """Record one rollback."""
        self.rollbacks += 1


@dc.dataclass(slots=True)
class RecordingCostRecorder:
    """Cost recorder fake capturing pins, provider calls, and roll-ups."""

    pins: list[tuple[str, tuple[CostProviderOperation, ...], BillingPeriodKey]] = (
        dc.field(default_factory=list)
    )
    pin_instants: list[dt.datetime | None] = dc.field(default_factory=list)
    provider_calls: list[ProviderCallRecord] = dc.field(default_factory=list)
    finalized: list[tuple[str, str | None]] = dc.field(default_factory=list)
    finalized_instants: list[dt.datetime | None] = dc.field(default_factory=list)
    pin_error: Exception | None = None
    snapshot: PricingSnapshot | None = None
    resolve_error: Exception | None = None
    resolved_instants: list[dt.datetime | None] = dc.field(default_factory=list)

    async def resolve_pricing_snapshot(
        self,
        provider: CostProviderOperation,
        *,
        at: dt.datetime | None = None,
    ) -> ResolvedProviderPricing:
        """Select the configured snapshot, or raise the configured failure.

        Parameters
        ----------
        provider : CostProviderOperation
            Provider operation the snapshot prices.
        at : dt.datetime | None, optional
            Instant the snapshot is selected for; recorded for assertions.

        Returns
        -------
        ResolvedProviderPricing
            The configured snapshot bound to *provider*.

        Raises
        ------
        AssertionError
            If no snapshot was configured on the fake.
        Exception
            The configured :attr:`resolve_error`, raised unchanged before
            selection to model a pricing-lookup failure.
        """  # ruff: ignore[extraneous-docstring-exception]  # resolve_error is a configured exception raised unchanged.
        if self.resolve_error is not None:
            raise self.resolve_error
        if self.snapshot is None:
            msg = "RecordingCostRecorder needs a snapshot to resolve"
            raise AssertionError(msg)
        self.resolved_instants.append(at)
        return ResolvedProviderPricing(
            operation=provider,
            snapshot=self.snapshot,
        )

    async def pin_run_pricing(
        self,
        workflow_run_id: str,
        providers: tuple[CostProviderOperation, ...],
        billing_period_key: BillingPeriodKey,
        *,
        at: dt.datetime | None = None,
    ) -> None:
        """Capture one pricing pin, or raise the configured pin failure."""
        if self.pin_error is not None:
            raise self.pin_error
        self.pins.append((workflow_run_id, providers, billing_period_key))
        self.pin_instants.append(at)

    async def record_provider_call(
        self,
        record: ProviderCallRecord,
    ) -> CostLedgerEntryId:
        """Capture one provider-call record."""
        self.provider_calls.append(record)
        return CostLedgerEntryId("entry:provider")

    async def finalize_run(
        self,
        workflow_run_id: str,
        workflow_node: str | None,
        *,
        recorded_at: dt.datetime | None = None,
    ) -> CostLedgerEntryId:
        """Capture one final roll-up request."""
        self.finalized.append((workflow_run_id, workflow_node))
        self.finalized_instants.append(recorded_at)
        return CostLedgerEntryId("entry:rollup")


def unit_of_work(
    *,
    status_error: Exception | None = None,
) -> RecordingUnitOfWork:
    """Build the unit-of-work fake for one persistence write."""
    return RecordingUnitOfWork(
        generation_runs=RecordingGenerationRuns(status_error=status_error),
        episodes=RecordingEpisodes(episode()),
    )


def persistence_context(uow: RecordingUnitOfWork) -> PersistenceContext:
    """Build a value-backed persistence runtime around an explicit UoW fake.

    Tests that need a cost recorder or a recording metrics sink replace the
    returned context with ``dataclasses.replace``, so this seam stays small.

    Returns
    -------
    PersistenceContext
        Runtime bound to the supplied unit-of-work fake.
    """
    return PersistenceContext(
        uow_factory=lambda: typ.cast("CanonicalUnitOfWork", uow),
        clock=clock,
    )


def persistence(uow: RecordingUnitOfWork) -> GenerationRunPersistence:
    """Build a persistence component around an explicit unit-of-work fake.

    Returns
    -------
    GenerationRunPersistence
        Persistence component bound to the supplied unit-of-work fake.
    """
    return GenerationRunPersistence(runtime=persistence_context(uow))

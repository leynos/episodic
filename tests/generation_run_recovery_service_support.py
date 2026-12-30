"""In-memory collaborators for generation-run recovery service tests."""

import asyncio
import dataclasses as dc
import datetime as dt  # ruff: ignore[typing-only-standard-library-import] - annotations are evaluated at runtime.
import typing as typ
import uuid

from episodic.canonical.domain import (
    GenerationEvent,
    GenerationRun,
    GenerationRunStatus,
)
from episodic.canonical.generation_quality import QaStatus, QualityMode
from episodic.canonical.generation_run_errors import (
    RunAlreadyTerminal,
    RunClaimMismatch,
    RunNotFound,
)
from episodic.canonical.generation_run_liveness import RunObservation
from episodic.canonical.generation_run_ports import GenerationRunStatusUpdate, event_seq
from episodic.cost.ports import CostLedgerEntryId
from tests.canonical_storage._generation_run_support import NOW

if typ.TYPE_CHECKING:
    from episodic.canonical.domain import JsonMapping
    from episodic.canonical.generation_claim import ExecutionClaim


class ObservationOverrides(typ.TypedDict, total=False):
    """Optional fields accepted by :func:`observation`."""

    status: GenerationRunStatus
    created_at: dt.datetime
    updated_at: dt.datetime | None
    started_at: dt.datetime | None
    lease_expires_at: dt.datetime | None
    oldest_open_checkpoint_at: dt.datetime | None


def observation(
    run_id: uuid.UUID,
    **overrides: typ.Unpack[ObservationOverrides],
) -> RunObservation:
    """Build one deterministic observation for a fake liveness port."""
    created_at = overrides.get("created_at", NOW)
    updated_at = overrides.get("updated_at")
    return RunObservation(
        run_id=run_id,
        status=overrides.get("status", GenerationRunStatus.RUNNING),
        created_at=created_at,
        updated_at=created_at if updated_at is None else updated_at,
        started_at=overrides.get("started_at"),
        lease_expires_at=overrides.get("lease_expires_at"),
        oldest_open_checkpoint_at=overrides.get("oldest_open_checkpoint_at"),
    )


def generation_run(
    run_id: uuid.UUID,
    *,
    status: GenerationRunStatus = GenerationRunStatus.RUNNING,
    created_at: dt.datetime = NOW,
) -> GenerationRun:
    """Build a domain generation run for an in-memory store."""
    return GenerationRun(
        id=run_id,
        episode_id=uuid.uuid7(),
        source_bundle_id=uuid.uuid7(),
        actor="operator@example.test",
        status=status,
        current_node=None,
        budget_snapshot={},
        configuration={},
        created_at=created_at,
        updated_at=created_at,
        started_at=None if status is GenerationRunStatus.PENDING else created_at,
        ended_at=created_at if status.is_terminal() else None,
        error_message=None,
        quality_mode=QualityMode.DRAFT_WITHOUT_QA,
        qa_status=QaStatus.SKIPPED,
        skip_qa_rationale="No-QA test run.",
    )


@dc.dataclass(frozen=True, slots=True)
class _StoreSnapshot:
    """Copy of mutable fake-store state for transaction rollback."""

    eligible: list[GenerationRun]
    events: dict[uuid.UUID, list[GenerationEvent]]
    runs: dict[uuid.UUID, GenerationRun]
    failed_batches: list[list[uuid.UUID]]
    claim_tokens: dict[uuid.UUID, uuid.UUID]


@dc.dataclass(slots=True)
class FakeGenerationRunStore:
    """In-memory run store recording reclamation, costs, and remedies."""

    eligible: list[GenerationRun] = dc.field(default_factory=list)
    skip_ids: set[uuid.UUID] = dc.field(default_factory=set)
    events: dict[uuid.UUID, list[GenerationEvent]] = dc.field(default_factory=dict)
    runs: dict[uuid.UUID, GenerationRun] = dc.field(default_factory=dict)
    claim_tokens: dict[uuid.UUID, uuid.UUID] = dc.field(default_factory=dict)
    fail_error: Exception | None = None
    fail_on_call: int | None = None
    cancel_stage: str | None = None
    calls: list[tuple[dt.datetime, int]] = dc.field(default_factory=list)
    failed_batches: list[list[uuid.UUID]] = dc.field(default_factory=list)
    commits: int = 0
    rollbacks: int = 0

    def snapshot(self) -> _StoreSnapshot:
        """Capture mutable state before a fake transaction starts."""
        return _StoreSnapshot(
            eligible=list(self.eligible),
            events={key: list(value) for key, value in self.events.items()},
            runs=dict(self.runs),
            failed_batches=[list(batch) for batch in self.failed_batches],
            claim_tokens=dict(self.claim_tokens),
        )

    def restore(self, snapshot: _StoreSnapshot) -> None:
        """Restore state captured at transaction entry."""
        self.eligible = snapshot.eligible
        self.events = snapshot.events
        self.runs = snapshot.runs
        self.failed_batches = snapshot.failed_batches
        self.claim_tokens = snapshot.claim_tokens

    def _check_cancel(self, stage: str) -> None:
        """Cancel the caller when the test asks this await to be interrupted."""
        if self.cancel_stage == stage:
            raise asyncio.CancelledError

    def _raise_if_configured_failure(self) -> None:
        """Raise the configured failure when this call should fail."""
        if self.fail_error is None:
            return
        if self.fail_on_call in {None, len(self.calls)}:
            raise self.fail_error

    async def fail_expired_leases(
        self,
        *,
        now: dt.datetime,
        limit: int = 100,
        run_ids: tuple[uuid.UUID, ...] | None = None,
    ) -> tuple[GenerationRun, ...]:
        """Reclaim the next eligible runs in memory."""
        self.calls.append((now, limit))
        self._check_cancel("fail_expired_leases")
        self._raise_if_configured_failure()
        candidates = self._eligible_candidates(run_ids)
        selected = [run for run in candidates if run.id not in self.skip_ids][:limit]
        selected_ids = {run.id for run in selected}
        self.eligible = [run for run in self.eligible if run.id not in selected_ids]
        failed = tuple(self._failed_run(run, now=now) for run in selected)
        self.failed_batches.append([run.id for run in failed])
        return failed

    def _eligible_candidates(
        self,
        run_ids: tuple[uuid.UUID, ...] | None,
    ) -> list[GenerationRun]:
        """Filter eligible runs by the optional observed allow-list."""
        if run_ids is None:
            return self.eligible
        return [run for run in self.eligible if run.id in run_ids]

    @staticmethod
    def _failed_run(run: GenerationRun, *, now: dt.datetime) -> GenerationRun:
        """Return the failed post-transition form of an eligible run."""
        return dc.replace(
            run,
            status=GenerationRunStatus.FAILED,
            current_node=None,
            ended_at=now,
            updated_at=now,
            error_message="Generation lease expired before the run finished.",
            error_category="launcher.lease_expired",
        )

    async def list_events(
        self,
        run_id: uuid.UUID,
        *,
        after_seq: int | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[GenerationEvent, ...]:
        """Return stored events for a run with simple pagination."""
        self._check_cancel("list_events")
        events = self.events.get(run_id, [])
        if after_seq is not None:
            events = [event for event in events if event.seq > after_seq]
        return tuple(events[offset : offset + limit])

    async def get_run(self, run_id: uuid.UUID) -> GenerationRun | None:
        """Return one run or None when it was never stored."""
        return self.runs.get(run_id, None)

    async def claim_run_for_execution(
        self,
        run_id: uuid.UUID,
        claim: ExecutionClaim,
    ) -> GenerationRun | None:
        """Claim a pending run in memory."""
        self._check_cancel("claim")
        run = self.runs.get(run_id)
        if run is None:
            raise RunNotFound(run_id)
        if run.status.is_terminal():
            raise RunAlreadyTerminal(run_id)
        if run.status is not GenerationRunStatus.PENDING:
            return None
        claimed = dc.replace(
            run,
            status=GenerationRunStatus.RUNNING,
            current_node=claim.current_node,
            started_at=claim.started_at,
            updated_at=claim.started_at,
        )
        self.runs[run_id] = claimed
        if claim.claim_token is not None:
            self.claim_tokens[run_id] = claim.claim_token
        return claimed

    async def claim_token_for(self, run_id: uuid.UUID) -> uuid.UUID | None:
        """Return the stored claim token for a run, if any."""
        return self.claim_tokens.get(run_id, None)

    async def lock_mutable_run(self, run_id: uuid.UUID) -> GenerationRun:
        """Return a mutable run; the fake serializes writers already."""
        run = self._require_mutable_run(run_id)
        if run.status.is_terminal():
            raise RunAlreadyTerminal(run_id)
        return run

    def _require_mutable_run(self, run_id: uuid.UUID) -> GenerationRun:
        """Return a mutable run or raise its not-found or terminal error."""
        run = self.runs.get(run_id)
        if run is None:
            raise RunNotFound(run_id)
        if run.status.is_terminal():
            raise RunAlreadyTerminal(run_id)
        return run

    def _require_matching_claim(
        self,
        run_id: uuid.UUID,
        update: GenerationRunStatusUpdate,
    ) -> None:
        """Reject a terminal update that omits or mismatches the claimed token."""
        stored_claim = self.claim_tokens.get(run_id)
        if not update.status.is_terminal() or stored_claim is None:
            return
        if update.claim_token != stored_claim:
            raise RunClaimMismatch(run_id)

    async def append_event(
        self,
        run_id: uuid.UUID,
        *,
        kind: str,
        payload: JsonMapping,
        occurred_at: dt.datetime | None = None,
    ) -> GenerationEvent:
        """Append one event while the run is mutable."""
        self._require_mutable_run(run_id)
        existing = self.events.setdefault(run_id, [])
        instant = occurred_at or NOW
        event = GenerationEvent(
            id=uuid.uuid7(),
            generation_run_id=run_id,
            seq=event_seq(len(existing) + 1),
            kind=kind,
            payload=payload,
            created_at=instant,
            occurred_at=instant,
        )
        existing.append(event)
        return event

    async def update_run_status(
        self,
        run_id: uuid.UUID,
        *,
        update: GenerationRunStatusUpdate,
    ) -> GenerationRun:
        """Apply a lifecycle transition to a stored run."""
        run = self._require_mutable_run(run_id)
        self._require_matching_claim(run_id, update)
        updated = dc.replace(
            run,
            status=update.status,
            current_node=update.current_node,
            ended_at=update.ended_at,
            error_message=update.error_message,
            error_category=update.error_category,
            updated_at=update.ended_at or run.updated_at,
        )
        self.runs[run_id] = updated
        return updated


@dc.dataclass(slots=True)
class FakeUnitOfWork:
    """Unit-of-work facade that snapshots fake store state per transaction."""

    store: FakeGenerationRunStore
    committed: bool = False
    _snapshot: _StoreSnapshot | None = None

    async def __aenter__(self) -> FakeUnitOfWork:
        """Begin a transaction, or cancel at the configured stage."""
        if self.store.cancel_stage == "enter":
            raise asyncio.CancelledError
        self._snapshot = self.store.snapshot()
        return self

    @property
    def generation_runs(self) -> FakeGenerationRunStore:
        """Expose the store through the unit-of-work port."""
        return self.store

    async def commit(self) -> None:
        """Commit or cancel before committing."""
        if self.store.cancel_stage == "commit":
            raise asyncio.CancelledError
        self.committed = True
        self.store.commits += 1
        self._snapshot = None

    async def rollback(self) -> None:
        """Roll back the current transaction."""
        if self._snapshot is not None:
            self.store.restore(self._snapshot)
        self.store.rollbacks += 1

    async def flush(self) -> None:
        """Flush has no separate storage effect in the fake."""

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object,
    ) -> None:
        """Restore staged state when the transaction did not commit."""
        del exc, traceback
        if not self.committed:
            if self._snapshot is not None:
                self.store.restore(self._snapshot)
            if exc_type is not None:
                self.store.rollbacks += 1


@dc.dataclass(slots=True)
class RecordingCostRecorder:
    """Cost recorder fake capturing pin, provider-call, and roll-up writes."""

    pins: list[tuple[str, object, object, object]] = dc.field(default_factory=list)
    provider_calls: list[object] = dc.field(default_factory=list)
    finalized: list[tuple[str, str | None, object]] = dc.field(default_factory=list)
    cancel_stage: str | None = None

    async def pin_run_pricing(
        self,
        workflow_run_id: str,
        providers: object,
        billing_period_key: object,
        *,
        at: object = None,
    ) -> None:
        """Capture one pricing pin."""
        if self.cancel_stage == "pin_run_pricing":
            raise asyncio.CancelledError
        self.pins.append((workflow_run_id, providers, billing_period_key, at))

    async def record_provider_call(self, record: object) -> CostLedgerEntryId:
        """Capture one provider-call record."""
        if self.cancel_stage in {"record_cost", "record_provider_call"}:
            raise asyncio.CancelledError
        self.provider_calls.append(record)
        return CostLedgerEntryId(f"entry:{len(self.provider_calls)}")

    async def finalize_run(
        self,
        workflow_run_id: str,
        workflow_node: str | None,
        *,
        recorded_at: object = None,
    ) -> CostLedgerEntryId:
        """Capture one run roll-up."""
        if self.cancel_stage == "finalize_run":
            raise asyncio.CancelledError
        self.finalized.append((workflow_run_id, workflow_node, recorded_at))
        return CostLedgerEntryId("entry:rollup")

"""Contract tests for generation-run port implementations.

These tests define the behavioural contract for generation-run adapters. Use
the `store` fixture plus `make_generation_run()` and `make_checkpoint()` when
adding scenarios for another implementation.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import uuid

import pytest

from episodic.canonical.adapters.generation_runs import InMemoryGenerationRunStore
from episodic.canonical.domain import (
    Checkpoint,
    CheckpointStatus,
    GenerationRun,
    GenerationRunStatus,
)
from episodic.canonical.generation_checkpoint_ports import (
    GenerationCheckpointPort,
)
from episodic.canonical.generation_claim import ExecutionClaim
from episodic.canonical.generation_quality import QaStatus, QualityMode
from episodic.canonical.generation_run_errors import (
    RunAlreadyTerminal,
    RunNotFound,
)
from episodic.canonical.generation_run_ports import (
    GenerationEventLog,
    GenerationRunPort,
    GenerationRunRepository,
    GenerationRunStatusUpdate,
    RunFilters,
    event_seq,
)
from tests.test_generation_run_port_contract_support import NoopGenerationRunPort

NOW = dt.datetime(2026, 6, 4, 8, 0, tzinfo=dt.UTC)


def make_generation_run(
    *,
    run_id: uuid.UUID | None = None,
    episode_id: uuid.UUID | None = None,
) -> GenerationRun:
    """Build a generation run for contract tests.

    Parameters
    ----------
    run_id : uuid.UUID | None
        Optional identifier to assign to the run. A UUIDv7 value is generated
        when omitted.
    episode_id : uuid.UUID | None
        Optional episode identifier to assign to the run. A UUIDv7 value is
        generated when omitted.

    Returns
    -------
    GenerationRun
        A pending run with deterministic timestamps, empty JSON mappings for
        budget and configuration, and no started or ended timestamp.
    """
    return GenerationRun(
        id=run_id or uuid.uuid7(),
        episode_id=episode_id or uuid.uuid7(),
        source_bundle_id=uuid.uuid7(),
        actor="editor@example.com",
        status=GenerationRunStatus.PENDING,
        current_node=None,
        budget_snapshot={},
        configuration={},
        created_at=NOW,
        updated_at=NOW,
        started_at=None,
        ended_at=None,
        error_message=None,
        quality_mode=QualityMode.DRAFT_WITHOUT_QA,
        qa_status=QaStatus.SKIPPED,
        skip_qa_rationale="No-QA vertical-slice draft.",
    )


def make_checkpoint(run_id: uuid.UUID) -> Checkpoint:
    """Build a created checkpoint attached to a run.

    Parameters
    ----------
    run_id : uuid.UUID
        Identifier of the generation run that owns the checkpoint.

    Returns
    -------
    Checkpoint
        A created checkpoint for the `review` node with an approval prompt,
        approve/request-changes/edit options, deterministic timestamp, and no
        reviewer response.
    """
    return Checkpoint(
        id=uuid.uuid7(),
        generation_run_id=run_id,
        node="review",
        prompt="Approve?",
        options=("approve", "request_changes", "edit"),
        status=CheckpointStatus.CREATED,
        created_at=NOW,
        responded_at=None,
        responded_by=None,
        response_action=None,
        response_payload={},
    )


@pytest.fixture
def store() -> InMemoryGenerationRunStore:
    """Create a deterministic in-memory store for each contract test."""
    return InMemoryGenerationRunStore(time_provider=lambda: NOW)


class TestGenerationRunRepository:
    """Contract tests for generation-run repository operations."""

    def test_in_memory_store_satisfies_generation_run_ports(self) -> None:
        """The reference adapter should structurally satisfy every port."""
        store = InMemoryGenerationRunStore()

        assert isinstance(store, GenerationRunRepository), (
            "store must implement GenerationRunRepository"
        )
        assert isinstance(store, GenerationEventLog), (
            "store must implement GenerationEventLog"
        )
        assert isinstance(store, GenerationCheckpointPort), (
            "store must implement GenerationCheckpointPort"
        )
        assert isinstance(store, GenerationRunPort), (
            "store must implement GenerationRunPort"
        )

    @pytest.mark.asyncio
    async def test_create_run_scopes_idempotency_key_to_principal(
        self,
        store: InMemoryGenerationRunStore,
    ) -> None:
        """A principal replays its run while another principal gets a new run."""
        first = make_generation_run()
        cross_principal = make_generation_run()
        replay = make_generation_run()

        stored_first = await store.create_run(
            first,
            idempotency_key="run-key",
            idempotency_principal_id="principal-a",
        )
        stored_cross_principal = await store.create_run(
            cross_principal,
            idempotency_key="run-key",
            idempotency_principal_id="principal-b",
        )
        stored_replay = await store.create_run(
            replay,
            idempotency_key="run-key",
            idempotency_principal_id="principal-a",
        )

        assert stored_cross_principal == cross_principal, (
            "cross-principal key reuse must create a distinct run"
        )
        assert stored_replay == stored_first, (
            "same-principal key replay must return first run"
        )
        assert await store.get_run(first.id) == stored_first, (
            "first run must be retrievable by ID"
        )
        assert await store.get_run(cross_principal.id) == stored_cross_principal, (
            "cross-principal run must be persisted"
        )
        assert await store.get_run(replay.id) is None, (
            "same-principal replay run must not be persisted"
        )

    @pytest.mark.asyncio
    async def test_list_runs_filters_by_episode_and_status(
        self,
        store: InMemoryGenerationRunStore,
    ) -> None:
        """Runs are listed by episode and can be narrowed by lifecycle status."""
        episode_id = uuid.uuid7()
        pending = await store.create_run(make_generation_run(episode_id=episode_id))
        running = await store.create_run(
            dc.replace(
                make_generation_run(episode_id=episode_id),
                status=GenerationRunStatus.RUNNING,
            )
        )
        await store.create_run(make_generation_run())

        assert await store.list_runs(episode_id) == (pending, running), (
            "store.list_runs should return pending and running runs for the episode"
        )
        assert await store.list_runs(
            episode_id,
            filters=RunFilters(status=GenerationRunStatus.RUNNING),
        ) == (running,), (
            "store.list_runs should honour GenerationRunStatus.RUNNING filter"
        )

    @pytest.mark.asyncio
    async def test_list_runs_rejects_negative_limit(
        self,
        store: InMemoryGenerationRunStore,
    ) -> None:
        """Run pagination limits must be non-negative."""
        with pytest.raises(ValueError, match="limit"):
            await store.list_runs(uuid.uuid7(), limit=-1)

    @pytest.mark.asyncio
    async def test_list_runs_rejects_negative_offset(
        self,
        store: InMemoryGenerationRunStore,
    ) -> None:
        """Run pagination offsets must be non-negative."""
        with pytest.raises(ValueError, match="offset"):
            await store.list_runs(uuid.uuid7(), offset=-1)

    @pytest.mark.asyncio
    async def test_claim_run_for_execution_is_first_writer_wins(
        self,
        store: InMemoryGenerationRunStore,
    ) -> None:
        """A pending run can be claimed once for execution."""
        run = await store.create_run(make_generation_run())

        results = await asyncio.gather(
            store.claim_run_for_execution(
                run.id,
                ExecutionClaim(
                    current_node="draft",
                    started_at=NOW,
                    lease_expires_at=NOW + dt.timedelta(minutes=5),
                ),
            ),
            store.claim_run_for_execution(
                run.id,
                ExecutionClaim(
                    current_node="draft",
                    started_at=NOW,
                    lease_expires_at=NOW + dt.timedelta(minutes=5),
                ),
            ),
        )
        claim_count = sum(result is not None for result in results)
        assert claim_count == 1, f"expected one successful claim, got {claim_count}"
        claimed = next(result for result in results if result is not None)
        assert claimed.status is GenerationRunStatus.RUNNING, (
            f"status: {claimed.status}"
        )
        assert claimed.current_node == "draft", f"node: {claimed.current_node!r}"
        assert claimed.started_at == NOW, f"started_at: {claimed.started_at!r}"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status",
        [
            GenerationRunStatus.SUCCEEDED,
            GenerationRunStatus.FAILED,
            GenerationRunStatus.CANCELLED,
        ],
    )
    async def test_claim_run_for_execution_rejects_terminal_runs(
        self,
        store: InMemoryGenerationRunStore,
        status: GenerationRunStatus,
    ) -> None:
        """Terminal runs cannot be reclaimed for execution."""
        run = await store.create_run(
            dc.replace(make_generation_run(), status=status, ended_at=NOW)
        )

        with pytest.raises(RunAlreadyTerminal, match="generation run is already"):
            await store.claim_run_for_execution(
                run.id,
                ExecutionClaim(
                    current_node="draft",
                    started_at=NOW,
                    lease_expires_at=NOW + dt.timedelta(minutes=5),
                ),
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("current_node", "ended_at", "message"),
        [
            ("complete", NOW, "terminal generation runs must not have a current node"),
            (None, None, "terminal generation runs must have an end time"),
        ],
    )
    async def test_update_run_status_rejects_invalid_terminal_lifecycle(
        self,
        store: InMemoryGenerationRunStore,
        current_node: str | None,
        ended_at: dt.datetime | None,
        message: str,
    ) -> None:
        """The in-memory adapter rejects terminal lifecycle invariant breaks."""
        run = await store.create_run(make_generation_run())

        with pytest.raises(ValueError, match=message):
            await store.update_run_status(
                run.id,
                update=GenerationRunStatusUpdate(
                    status=GenerationRunStatus.SUCCEEDED,
                    current_node=current_node,
                    ended_at=ended_at,
                ),
            )
        assert await store.get_run(run.id) == run, (
            "Invalid terminal update must not persist."
        )


class TestGenerationEventLog:
    """Contract tests for generation event-log operations."""

    @pytest.mark.asyncio
    async def test_append_event_allocates_gap_free_sequences(
        self,
        store: InMemoryGenerationRunStore,
    ) -> None:
        """Callers never supply event sequence numbers."""
        run = await store.create_run(make_generation_run())

        first = await store.append_event(run.id, kind="created", payload={"step": 1})
        second = await store.append_event(run.id, kind="started", payload={"step": 2})
        events = await store.list_events(run.id)

        assert first.seq == 1, "first event sequence should be 1"
        assert second.seq == 2, "second event sequence should be 2"
        assert events == (first, second), "events should contain first then second"
        assert await store.list_events(run.id, after_seq=event_seq(1)) == (second,), (
            "list_events after seq 1 should return only the second event"
        )
        with pytest.raises(ValueError, match="after_seq and offset cannot be combined"):
            await store.list_events(run.id, after_seq=event_seq(1), offset=1)

    @pytest.mark.asyncio
    async def test_append_event_rejects_unknown_run(
        self,
        store: InMemoryGenerationRunStore,
    ) -> None:
        """Appending to a missing run should fail with the domain error."""
        with pytest.raises(RunNotFound, match=r"unknown generation run:"):
            await store.append_event(uuid.uuid7(), kind="created", payload={})


class TestLeaseReclamationContract:
    """Contract tests for the lease-reclamation argument checks.

    The in-memory adapter reclaims nothing because it cannot store a lease, so
    its *result* carries no signal. The caller-error contract still applies:
    both adapters share one validator, and a zero or negative batch limit must
    be refused rather than silently returning an empty batch that a caller
    could mistake for "nothing to reclaim".
    """

    @pytest.mark.parametrize("limit", [0, -1])
    @pytest.mark.asyncio
    async def test_fail_expired_leases_rejects_non_positive_limit(
        self,
        store: InMemoryGenerationRunStore,
        limit: int,
    ) -> None:
        """A non-positive limit is a caller error, even for the no-op adapter."""
        with pytest.raises(ValueError, match="limit must be a positive integer"):
            await store.fail_expired_leases(now=NOW, limit=limit)


class TestCompositeProtocol:
    """Contract tests for the composite generation-run protocol."""

    def test_noop_composite_protocol_stub_typechecks(self) -> None:
        """A class implementing every method should satisfy the composite port."""
        noop_port: GenerationRunPort = NoopGenerationRunPort()
        assert isinstance(noop_port, GenerationRunPort), (
            f"expected no-op port to satisfy GenerationRunPort: {noop_port!r}"
        )

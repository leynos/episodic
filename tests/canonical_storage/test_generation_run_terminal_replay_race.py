"""Real-PostgreSQL tests: terminal transactions replay suspended usage.

py-pglite serves one connection, so these tests run only when
``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL server.

A running run has a committed suspended spool row. The success and failure
terminal writers must replay that row inside their own transaction, cost it,
and retire it; an unauthorized failure writer must not replay it, and a
terminal write that rolls back must leave the row suspended with no draft
event committed.
"""

import datetime as dt
import pathlib  # ruff: ignore[typing-only-standard-library-import] - pytest resolves annotations at collection.
import typing as typ
import uuid

import pytest

from episodic.canonical.domain import (
    GenerationRunStatus,
    WorkflowCheckpointStatus,
)
from episodic.canonical.generation_claim import ExecutionClaim
from episodic.canonical.generation_usage_spool_ports import UsageSpoolRecord
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.usage_spool import SqlAlchemyGenerationUsageSpool
from episodic.generation.launcher_failure import GenerationRunFailurePersistence
from episodic.generation.launcher_persistence import (
    GenerationRunPersistence,
    PersistenceContext,
)
from episodic.generation.launcher_support import (
    ClaimedRun,
    ClaimToken,
    Failure,
    RunClaim,
)
from episodic.generation.launcher_support_events import draft_generated_payload
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage import (
    test_generation_run_recovery_pricing_pin as pricing_pin_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_spool_snapshot_race as snapshot_race,
)
from tests.canonical_storage._generation_run_support import (
    NOW,
    claim_run_in_independent_uow,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.generation_run_launcher_support import (
    draft_result,
    prepare_pending_run,
    valid_tei,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

__all__ = ["postgres_factory"]

_CARD_EFFECTIVE = dt.datetime(2026, 6, 1, tzinfo=dt.UTC)
_CARD_RATES = {"input_tokens": 10, "output_tokens": 10}
_LEASE_EXPIRY = NOW + dt.timedelta(minutes=15)


def _failure() -> Failure:
    """Return the failure recorded by the terminal failure tests."""
    return Failure(message="Worker shut down.", category="launcher.shutdown")


def _catalogue(tmp_path: pathlib.Path) -> pricing_pin_race.FilePricingCatalogue:
    """Write one June card and return a catalogue over it."""
    pricing_pin_race._write_card(
        tmp_path,
        filename="openai-2026-06.yaml",
        effective_from=_CARD_EFFECTIVE,
        rates=_CARD_RATES,
    )
    return pricing_pin_race._catalogue(tmp_path)


def _runtime(
    factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
    *,
    uow_factory: cabc.Callable[[], SqlAlchemyUnitOfWork] | None = None,
) -> PersistenceContext:
    """Build a persistence runtime with a real recorder over *tmp_path*."""
    catalogue = _catalogue(tmp_path)
    build_uow = (
        (lambda: SqlAlchemyUnitOfWork(factory)) if uow_factory is None else uow_factory
    )
    return PersistenceContext(
        uow_factory=build_uow,
        clock=lambda: NOW,
        cost_recorder_factory=pricing_pin_race._cost_recorder_factory(catalogue),
    )


async def _seed_running_run(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Persist a pending run, claim it, and return its ids and proof."""
    run_id, episode_id = await prepare_pending_run(factory)
    proof = uuid.uuid4()
    claimed = await claim_run_in_independent_uow(
        factory,
        run_id,
        ExecutionClaim(
            current_node="draft",
            started_at=NOW,
            lease_expires_at=_LEASE_EXPIRY,
            claim_token=proof,
        ),
    )
    assert claimed is not None, "the pending run must be claimable"
    return run_id, episode_id, proof


async def _save_spool_row(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    proof: uuid.UUID,
) -> None:
    """Commit one suspended usage spool row for the run."""
    draft = draft_result(valid_tei())
    await SqlAlchemyGenerationUsageSpool(factory).save(
        UsageSpoolRecord(
            run_id=run_id,
            provider_response_id=draft.provider_response_id,
            claim_proof=proof,
            captured_at=NOW,
            draft_payload=draft_generated_payload(
                draft,
                provider_name="openai",
                provider_operation="chat_completions",
            ),
        )
    )


async def _spool_status(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> WorkflowCheckpointStatus | None:
    """Return the committed spool row status for *run_id*."""
    row = await snapshot_race._spool_row(factory, run_id)
    return None if row is None else row[0]


def _draft_started_at() -> dt.datetime:
    """Return the fixture draft's captured provider-call start instant."""
    usage = draft_result(valid_tei()).provider_call_usage
    assert usage is not None, "the draft fixture needs provider call usage"
    instant = usage.started_at
    assert instant is not None, "the draft fixture needs a call start"
    return instant


async def _assert_replayed_costs(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> None:
    """Assert the replayed draft is costed once with one June pin."""
    ledger = await pricing_pin_race._ledger_rows(factory, run_id)
    assert [row.scope for row in ledger] == ["provider_call", "task"], ledger
    assert ledger[0].computed_cost_minor == 300, ledger[0]
    assert ledger[0].recorded_at == _draft_started_at(), ledger[0]
    assert ledger[0].billing_period_key == "2026-06", ledger[0]
    pins = await pricing_pin_race._pin_rows(factory, run_id)
    assert len(pins) == 1, pins
    assert pins[0].billing_period_key == "2026-06", pins[0]


async def _claimed(
    factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    episode_id: uuid.UUID,
    proof: uuid.UUID,
) -> ClaimedRun:
    """Load the running run and episode into a claimed-run value."""
    async with SqlAlchemyUnitOfWork(factory) as uow:
        run = await uow.generation_runs.get_run(run_id)
        episode = await uow.episodes.get(episode_id)
    assert run is not None, f"run {run_id} was not persisted"
    assert episode is not None, f"episode {episode_id} was not persisted"
    return ClaimedRun(
        run=run,
        episode=episode,
        sources=(),
        presenter_profiles=(),
        token=ClaimToken(run_id, proof=proof),
    )


@pytest.mark.asyncio
async def test_failure_replays_suspended_usage_inside_its_transaction(
    postgres_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """An authorized failure replays and costs the suspended spool row."""
    factory = postgres_factory
    run_id, _, proof = await _seed_running_run(factory)
    await _save_spool_row(factory, run_id, proof)
    runtime = _runtime(factory, tmp_path)
    failures = GenerationRunFailurePersistence(
        runtime=runtime,
        record_costs=GenerationRunPersistence(runtime=runtime).record_costs,
    )

    outcome = await failures.record_failure(
        run_id,
        _failure(),
        claim=RunClaim(proof=proof),
    )

    assert outcome.written, outcome
    status, kinds = await failed_race._load(factory, run_id)
    assert status is GenerationRunStatus.FAILED, (status, kinds)
    assert kinds == ["draft.generated", "run.failed"], kinds
    assert await _spool_status(factory, run_id) is WorkflowCheckpointStatus.RESUMED, (
        "the replay must resume the spool row"
    )
    await _assert_replayed_costs(factory, run_id)


@pytest.mark.asyncio
async def test_success_replays_suspended_usage_inside_its_transaction(
    postgres_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """A success replays the suspended row before its terminal write."""
    factory = postgres_factory
    run_id, episode_id, proof = await _seed_running_run(factory)
    await _save_spool_row(factory, run_id, proof)
    claimed = await _claimed(factory, run_id, episode_id, proof)
    runtime = _runtime(factory, tmp_path)

    await GenerationRunPersistence(runtime=runtime).persist_success(
        claimed, draft_result(valid_tei())
    )

    status, kinds = await failed_race._load(factory, run_id)
    assert status is GenerationRunStatus.SUCCEEDED, (status, kinds)
    assert kinds == ["draft.generated", "tei.persisted", "run.succeeded"], kinds
    assert await _spool_status(factory, run_id) is WorkflowCheckpointStatus.RESUMED, (
        "the replay must resume the spool row"
    )
    await _assert_replayed_costs(factory, run_id)


@pytest.mark.asyncio
async def test_unauthorized_failure_leaves_usage_suspended(
    postgres_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """A failure writer without authority must not replay the spool row."""
    factory = postgres_factory
    run_id, _, proof = await _seed_running_run(factory)
    await _save_spool_row(factory, run_id, proof)
    runtime = _runtime(factory, tmp_path)

    outcome = await GenerationRunFailurePersistence(runtime=runtime).record_failure(
        run_id,
        _failure(),
        claim=RunClaim(proof=uuid.uuid4()),
    )

    assert not outcome.written, outcome
    status, kinds = await failed_race._load(factory, run_id)
    assert status is GenerationRunStatus.RUNNING, (status, kinds)
    assert "draft.generated" not in kinds, kinds
    assert await _spool_status(factory, run_id) is WorkflowCheckpointStatus.SUSPENDED, (
        "the spool row must stay suspended"
    )
    assert not await pricing_pin_race._ledger_rows(factory, run_id), (
        "no ledger entry may be written"
    )


@pytest.mark.asyncio
async def test_rolled_back_failure_keeps_usage_suspended(
    postgres_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """A refused terminal status discards the replay with its transaction."""
    factory = postgres_factory
    run_id, _, proof = await _seed_running_run(factory)
    await _save_spool_row(factory, run_id, proof)
    runtime = _runtime(
        factory,
        tmp_path,
        uow_factory=lambda: failed_race._TerminalRefusingUnitOfWork(factory),
    )
    failures = GenerationRunFailurePersistence(
        runtime=runtime,
        record_costs=GenerationRunPersistence(runtime=runtime).record_costs,
    )

    with pytest.raises(RuntimeError, match="injected terminal status failure"):
        await failures.record_failure(
            run_id,
            _failure(),
            claim=RunClaim(proof=proof),
        )

    status, kinds = await failed_race._load(factory, run_id)
    assert status is GenerationRunStatus.RUNNING, (status, kinds)
    assert "draft.generated" not in kinds, kinds
    assert await _spool_status(factory, run_id) is WorkflowCheckpointStatus.SUSPENDED, (
        "the spool row must stay suspended"
    )
    assert not await pricing_pin_race._ledger_rows(factory, run_id), (
        "no ledger entry may be written"
    )

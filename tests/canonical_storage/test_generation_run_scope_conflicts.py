"""SQL-backed scope, conditional-status, and ingestion-reuse tests.

These tests cover the typed creation-scope round trip, conditional status
updates against a claimed run, and ingestion-key reuse with changed inputs.
"""

import dataclasses as dc
import datetime as dt
import typing as typ
import uuid

import pytest

from episodic.canonical.domain import (
    GenerationRun,
    GenerationRunStatus,
    GenerationScope,
    GenerationScopeKind,
)
from episodic.canonical.generation_claim import ExecutionClaim
from episodic.canonical.generation_run_errors import RunStatusConflict
from episodic.canonical.generation_run_ports import GenerationRunStatusUpdate
from episodic.canonical.storage import (
    GenerationRunRecord,
    SqlAlchemyUnitOfWork,
)
from episodic.generation.ingestion_run_creation import persist_ingestion_run
from episodic.generation.run_creation_errors import (
    RunRequestConflictError,
    RunScopeConflictError,
)
from episodic.generation.run_scheduling import LaunchFailure, record_launch_failure
from tests.canonical_storage._generation_run_support import (
    NOW,
    make_generation_run,
    persist_generation_run_prerequisites,
)

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


async def _store_legacy_run(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    episode_id: uuid.UUID,
    source_bundle_id: uuid.UUID,
    key: str,
) -> tuple[GenerationRun, GenerationRun]:
    """Store an unmarked pre-scope run under a durable key."""
    legacy = dc.replace(
        make_generation_run(),
        episode_id=episode_id,
        source_bundle_id=source_bundle_id,
    )
    await persist_generation_run_prerequisites(session_factory, legacy)
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        stored = await uow.generation_runs.create_run(
            legacy,
            idempotency_key=key,
            idempotency_principal_id=legacy.actor,
        )
        await uow.commit()
    return legacy, stored


@pytest.mark.asyncio
async def test_generation_run_scope_round_trips_through_sql(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The typed scope round-trips and its marker never enters the domain."""
    scope = GenerationScope(
        episode_id=uuid.uuid7(),
        fingerprint="accepted-input-fingerprint",
        kind=GenerationScopeKind.EPISODE_REGENERATION,
    )
    run = dc.replace(make_generation_run(), creation_scope=scope)
    await persist_generation_run_prerequisites(session_factory, run)

    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.generation_runs.create_run(run)
        await uow.commit()

    async with session_factory() as session:
        record = await session.get(GenerationRunRecord, run.id)
    assert record is not None, "the run record must be persisted"
    assert "_episodic_generation_scope" in record.configuration, record.configuration

    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        loaded = await uow.generation_runs.get_run(run.id)

    assert loaded is not None, "the run must be readable"
    assert loaded.creation_scope == scope, loaded.creation_scope
    assert loaded.configuration == run.configuration, loaded.configuration


@pytest.mark.asyncio
async def test_expected_status_conflict_leaves_a_claimed_run_running(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A conditional update against a claimed run raises and changes nothing."""
    run = make_generation_run()
    await persist_generation_run_prerequisites(session_factory, run)
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.generation_runs.create_run(run)
        await uow.generation_runs.claim_run_for_execution(
            run.id,
            ExecutionClaim(
                current_node="draft",
                started_at=NOW,
                lease_expires_at=NOW + dt.timedelta(minutes=5),
            ),
        )
        await uow.commit()

    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        with pytest.raises(RunStatusConflict):
            await uow.generation_runs.update_run_status(
                run.id,
                update=GenerationRunStatusUpdate(
                    status=GenerationRunStatus.FAILED,
                    current_node=None,
                    ended_at=NOW,
                    error_message="stale failure",
                    expected_status=GenerationRunStatus.PENDING,
                ),
            )

    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        loaded = await uow.generation_runs.get_run(run.id)
    assert loaded is not None, "the run must still exist"
    assert loaded.status is GenerationRunStatus.RUNNING, loaded.status


@pytest.mark.asyncio
async def test_launch_failure_recording_leaves_a_claimed_run_unchanged(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Recording a launch failure after a claim is a no-op."""
    run = make_generation_run()
    await persist_generation_run_prerequisites(session_factory, run)
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.generation_runs.create_run(run)
        await uow.generation_runs.claim_run_for_execution(
            run.id,
            ExecutionClaim(
                current_node="draft",
                started_at=NOW,
                lease_expires_at=NOW + dt.timedelta(minutes=5),
            ),
        )
        await uow.commit()

    await record_launch_failure(
        lambda: SqlAlchemyUnitOfWork(session_factory),
        run.id,
        LaunchFailure(
            message="capacity exhausted",
            category="launcher.overloaded",
        ),
        clock=lambda: NOW,
    )

    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        loaded = await uow.generation_runs.get_run(run.id)
    assert loaded is not None, "the run must still exist"
    assert loaded.status is GenerationRunStatus.RUNNING, loaded.status
    assert loaded.error_category is None, loaded.error_category


@pytest.mark.asyncio
async def test_ingestion_reuse_rejects_changed_inputs(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A reused ingestion key returns the stored run only for matching inputs."""
    episode_id = uuid.uuid7()
    base = dc.replace(
        make_generation_run(),
        episode_id=episode_id,
        creation_scope=GenerationScope(
            episode_id=episode_id,
            fingerprint="first-fingerprint",
            kind=GenerationScopeKind.INGESTION,
        ),
    )
    await persist_generation_run_prerequisites(session_factory, base)
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        stored = await persist_ingestion_run(
            uow,
            base,
            idempotency_key="intake-key",
        )
        await uow.commit()

    changed = dc.replace(
        base,
        id=uuid.uuid7(),
        creation_scope=GenerationScope(
            episode_id=episode_id,
            fingerprint="changed-fingerprint",
            kind=GenerationScopeKind.INGESTION,
        ),
    )
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        with pytest.raises(RunRequestConflictError):
            await persist_ingestion_run(
                uow,
                changed,
                idempotency_key="intake-key",
            )

    matching = dc.replace(base, id=uuid.uuid7())
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        again = await persist_ingestion_run(
            uow,
            matching,
            idempotency_key="intake-key",
        )
    assert again.id == stored.id, again.id


@pytest.mark.asyncio
async def test_legacy_unmarked_ingestion_run_is_reused(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An identical retry recovers a pre-scope ingestion run."""
    episode_id = uuid.uuid7()
    legacy, stored = await _store_legacy_run(
        session_factory,
        episode_id=episode_id,
        source_bundle_id=uuid.uuid7(),
        key="legacy-key",
    )
    assert legacy.creation_scope is None, legacy.creation_scope
    proposal = dc.replace(
        legacy,
        id=uuid.uuid7(),
        creation_scope=GenerationScope(
            episode_id=episode_id,
            fingerprint="proposed-fingerprint",
            kind=GenerationScopeKind.INGESTION,
        ),
    )

    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        reused = await persist_ingestion_run(
            uow,
            proposal,
            idempotency_key="legacy-key",
        )

    assert reused.id == stored.id, reused.id


@pytest.mark.asyncio
async def test_legacy_unmarked_ingestion_run_rejects_changed_inputs(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A changed retry of a pre-scope ingestion run is still a conflict."""
    episode_id = uuid.uuid7()
    legacy, _ = await _store_legacy_run(
        session_factory,
        episode_id=episode_id,
        source_bundle_id=uuid.uuid7(),
        key="legacy-key",
    )
    changed = dc.replace(
        legacy,
        id=uuid.uuid7(),
        skip_qa_rationale="Changed rationale.",
        creation_scope=GenerationScope(
            episode_id=episode_id,
            fingerprint="changed-fingerprint",
            kind=GenerationScopeKind.INGESTION,
        ),
    )

    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        with pytest.raises(RunRequestConflictError):
            await persist_ingestion_run(uow, changed, idempotency_key="legacy-key")


@pytest.mark.asyncio
async def test_ingestion_reuse_rejects_a_regeneration_scope(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A key that resolves to a regeneration run never returns it."""
    episode_id = uuid.uuid7()
    regeneration = dc.replace(
        make_generation_run(),
        episode_id=episode_id,
        creation_scope=GenerationScope(
            episode_id=episode_id,
            fingerprint="regeneration-fingerprint",
            kind=GenerationScopeKind.EPISODE_REGENERATION,
        ),
    )
    await persist_generation_run_prerequisites(session_factory, regeneration)
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.generation_runs.create_run(
            regeneration,
            idempotency_key="cross-key",
            idempotency_principal_id=regeneration.actor,
        )
        await uow.commit()

    proposal = dc.replace(
        regeneration,
        id=uuid.uuid7(),
        creation_scope=GenerationScope(
            episode_id=episode_id,
            fingerprint="ingestion-fingerprint",
            kind=GenerationScopeKind.INGESTION,
        ),
    )
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        with pytest.raises(RunScopeConflictError):
            await persist_ingestion_run(uow, proposal, idempotency_key="cross-key")


@pytest.mark.asyncio
async def test_legacy_inputs_distinguish_json_true_from_one(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Canonical encoding treats a boolean budget value as changed input."""
    episode_id = uuid.uuid7()
    legacy = dc.replace(
        make_generation_run(),
        episode_id=episode_id,
        source_bundle_id=uuid.uuid7(),
        budget_snapshot={"limit_usd": 1},
    )
    await persist_generation_run_prerequisites(session_factory, legacy)
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.generation_runs.create_run(
            legacy,
            idempotency_key="legacy-key",
            idempotency_principal_id=legacy.actor,
        )
        await uow.commit()
    changed = dc.replace(
        legacy,
        id=uuid.uuid7(),
        budget_snapshot={"limit_usd": True},
        creation_scope=GenerationScope(
            episode_id=episode_id,
            fingerprint="changed-fingerprint",
            kind=GenerationScopeKind.INGESTION,
        ),
    )

    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        with pytest.raises(RunRequestConflictError):
            await persist_ingestion_run(uow, changed, idempotency_key="legacy-key")


@pytest.mark.asyncio
async def test_legacy_inputs_treat_equivalent_json_numbers_as_equal(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """JSONB integer normalization still matches the retried float value."""
    episode_id = uuid.uuid7()
    legacy = dc.replace(
        make_generation_run(),
        episode_id=episode_id,
        source_bundle_id=uuid.uuid7(),
        budget_snapshot={"limit_usd": 10**20},
    )
    await persist_generation_run_prerequisites(session_factory, legacy)
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        stored = await uow.generation_runs.create_run(
            legacy,
            idempotency_key="legacy-key",
            idempotency_principal_id=legacy.actor,
        )
        await uow.commit()
    retry = dc.replace(
        legacy,
        id=uuid.uuid7(),
        budget_snapshot={"limit_usd": 1e20},
        creation_scope=GenerationScope(
            episode_id=episode_id,
            fingerprint="proposed-fingerprint",
            kind=GenerationScopeKind.INGESTION,
        ),
    )

    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        reused = await persist_ingestion_run(uow, retry, idempotency_key="legacy-key")

    assert reused.id == stored.id, reused.id

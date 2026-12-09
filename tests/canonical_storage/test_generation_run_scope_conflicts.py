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

    from episodic.canonical.domain_enums import JsonMapping


def _ingestion_scope(episode_id: uuid.UUID, fingerprint: str) -> GenerationScope:
    """Return an ingestion creation scope for one test episode."""
    return GenerationScope(
        episode_id=episode_id,
        fingerprint=fingerprint,
        kind=GenerationScopeKind.INGESTION,
    )


def _legacy_run(
    episode_id: uuid.UUID,
    *,
    budget_snapshot: JsonMapping | None = None,
) -> GenerationRun:
    """Return an unmarked run written before typed scopes."""
    run = dc.replace(
        make_generation_run(),
        episode_id=episode_id,
        source_bundle_id=uuid.uuid7(),
    )
    if budget_snapshot is None:
        return run
    return dc.replace(run, budget_snapshot=budget_snapshot)


async def _store_run(
    session_factory: async_sessionmaker[AsyncSession],
    run: GenerationRun,
    key: str,
) -> GenerationRun:
    """Persist a run's prerequisites and store it under a durable key."""
    await persist_generation_run_prerequisites(session_factory, run)
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        stored = await uow.generation_runs.create_run(
            run,
            idempotency_key=key,
            idempotency_principal_id=run.actor,
        )
        await uow.commit()
    return stored


async def _reuse(
    session_factory: async_sessionmaker[AsyncSession],
    run: GenerationRun,
    key: str,
) -> GenerationRun:
    """Persist an ingestion run through the scope guard."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        return await persist_ingestion_run(uow, run, idempotency_key=key)


async def _require_conflict(
    session_factory: async_sessionmaker[AsyncSession],
    run: GenerationRun,
    key: str,
    error: type[Exception],
) -> None:
    """Assert that the scope guard rejects a run with the given error."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        with pytest.raises(error):
            await persist_ingestion_run(uow, run, idempotency_key=key)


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
        creation_scope=_ingestion_scope(episode_id, "first-fingerprint"),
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
        creation_scope=_ingestion_scope(episode_id, "changed-fingerprint"),
    )
    await _require_conflict(
        session_factory, changed, "intake-key", RunRequestConflictError
    )

    matching = dc.replace(base, id=uuid.uuid7())
    again = await _reuse(session_factory, matching, "intake-key")
    assert again.id == stored.id, again.id


@pytest.mark.asyncio
async def test_legacy_unmarked_ingestion_run_is_reused(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An identical retry recovers a pre-scope ingestion run."""
    episode_id = uuid.uuid7()
    legacy = _legacy_run(episode_id)
    stored = await _store_run(session_factory, legacy, "legacy-key")
    assert legacy.creation_scope is None, legacy.creation_scope
    proposal = dc.replace(
        legacy,
        id=uuid.uuid7(),
        creation_scope=_ingestion_scope(episode_id, "proposed-fingerprint"),
    )

    reused = await _reuse(session_factory, proposal, "legacy-key")

    assert reused.id == stored.id, reused.id


@pytest.mark.parametrize(
    ("budget_snapshot", "change"),
    [
        (None, {"skip_qa_rationale": "Changed rationale."}),
        ({"limit_usd": 1}, {"budget_snapshot": {"limit_usd": True}}),
    ],
    ids=["rationale", "boolean-budget"],
)
@pytest.mark.asyncio
async def test_legacy_unmarked_ingestion_run_rejects_changed_inputs(
    session_factory: async_sessionmaker[AsyncSession],
    budget_snapshot: JsonMapping | None,
    change: dict[str, object],
) -> None:
    """A changed retry of a pre-scope ingestion run is still a conflict."""
    episode_id = uuid.uuid7()
    legacy = _legacy_run(episode_id, budget_snapshot=budget_snapshot)
    await _store_run(session_factory, legacy, "legacy-key")
    changed = dc.replace(
        legacy,
        id=uuid.uuid7(),
        creation_scope=_ingestion_scope(episode_id, "changed-fingerprint"),
        **change,
    )

    await _require_conflict(
        session_factory, changed, "legacy-key", RunRequestConflictError
    )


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
    await _store_run(session_factory, regeneration, "cross-key")

    proposal = dc.replace(
        regeneration,
        id=uuid.uuid7(),
        creation_scope=_ingestion_scope(episode_id, "ingestion-fingerprint"),
    )
    await _require_conflict(
        session_factory, proposal, "cross-key", RunScopeConflictError
    )


@pytest.mark.parametrize(
    ("stored_limit", "retry_limit"),
    [(10**20, 1e20), (10**23, 1e23)],
    ids=["exact-float", "inexact-float"],
)
@pytest.mark.asyncio
async def test_legacy_inputs_treat_equivalent_json_numbers_as_equal(
    session_factory: async_sessionmaker[AsyncSession],
    stored_limit: int,
    retry_limit: float,
) -> None:
    """JSONB integer normalization still matches the retried float value."""
    episode_id = uuid.uuid7()
    legacy = _legacy_run(episode_id, budget_snapshot={"limit_usd": stored_limit})
    stored = await _store_run(session_factory, legacy, "legacy-key")
    retry = dc.replace(
        legacy,
        id=uuid.uuid7(),
        budget_snapshot={"limit_usd": retry_limit},
        creation_scope=_ingestion_scope(episode_id, "proposed-fingerprint"),
    )

    reused = await _reuse(session_factory, retry, "legacy-key")

    assert reused.id == stored.id, reused.id

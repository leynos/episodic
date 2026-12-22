"""Property tests that SQL reclamation agrees with domain eligibility (INV-AGREE)."""

import dataclasses as dc
import datetime as dt
import typing as typ

import hypothesis.strategies as st
import pytest
import sqlalchemy as sa
from hypothesis import HealthCheck, event, example, given, settings

from episodic.canonical.domain import CheckpointStatus, GenerationRunStatus
from episodic.canonical.generation_run_liveness import is_reclaimable
from episodic.canonical.storage.generation_run_liveness import (
    SqlAlchemyGenerationRunLivenessReader,
)
from episodic.canonical.storage.generation_run_models import GenerationRunRecord
from tests.canonical_storage._generation_run_lease_support import (
    create_runs,
    reclaim,
)
from tests.canonical_storage._generation_run_liveness_support import (
    checkpoint_record,
)
from tests.canonical_storage._generation_run_support import NOW, make_generation_run

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    type SessionFactory = async_sessionmaker[AsyncSession]
else:
    type SessionFactory = object

_STATUSES = st.sampled_from(tuple(GenerationRunStatus))
_LEASE_DELTAS = st.sampled_from((
    None,
    dt.timedelta(seconds=-1),
    dt.timedelta(0),
    dt.timedelta(seconds=1),
))
_CHECKPOINT_STATUSES = st.sampled_from(tuple(CheckpointStatus))


@dc.dataclass(frozen=True, slots=True)
class RunSpec:
    """One generated run shape for the agreement property."""

    status: GenerationRunStatus
    lease_delta: dt.timedelta | None
    checkpoint_statuses: tuple[CheckpointStatus, ...]


@st.composite
def _specs(draw: st.DrawFn) -> tuple[RunSpec, ...]:
    """Generate up to six runs covering every status, lease, and checkpoint."""
    count = draw(st.integers(min_value=0, max_value=6))
    specs = [
        RunSpec(
            status=draw(_STATUSES),
            lease_delta=draw(_LEASE_DELTAS),
            checkpoint_statuses=tuple(draw(st.lists(_CHECKPOINT_STATUSES, max_size=2))),
        )
        for _ in range(count)
    ]
    if not any(spec.status is GenerationRunStatus.RUNNING for spec in specs):
        specs.append(RunSpec(GenerationRunStatus.RUNNING, dt.timedelta(seconds=-1), ()))
    if not any(spec.checkpoint_statuses for spec in specs):
        specs.append(
            RunSpec(
                GenerationRunStatus.RUNNING,
                dt.timedelta(seconds=-1),
                (CheckpointStatus.CREATED,),
            )
        )
    return tuple(specs)


async def _seed_specs(
    factory: SessionFactory,
    specs: tuple[RunSpec, ...],
) -> list[uuid.UUID]:
    """Persist generated runs and their checkpoints, returning their ids."""
    runs = [make_generation_run() for _ in specs]
    await create_runs(factory, runs)
    run_ids = [run.id for run in runs]
    async with factory() as session:
        for run, spec in zip(runs, specs, strict=True):
            await session.execute(
                sa
                .update(GenerationRunRecord)
                .where(GenerationRunRecord.id == run.id)
                .values(
                    status=spec.status,
                    updated_at=NOW - dt.timedelta(minutes=1),
                    started_at=NOW - dt.timedelta(hours=1),
                    lease_expires_at=(
                        None if spec.lease_delta is None else NOW + spec.lease_delta
                    ),
                    ended_at=NOW if spec.status.is_terminal() else None,
                )
            )
            for offset, checkpoint_status in enumerate(spec.checkpoint_statuses):
                session.add(
                    checkpoint_record(
                        run.id,
                        status=checkpoint_status,
                        created_at=NOW - dt.timedelta(hours=offset + 1),
                    )
                )
        await session.commit()
    return run_ids


async def _reclaimable_from_reader(
    factory: SessionFactory,
) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """Return observed reclaimable ids and observed open-checkpoint ids."""
    reader = SqlAlchemyGenerationRunLivenessReader(factory)
    reclaimable: set[uuid.UUID] = set()
    observed: set[uuid.UUID] = set()
    async for page in reader.observe_non_terminal_runs(page_size=50):
        for observation in page.observations:
            observed.add(observation.run_id)
            if is_reclaimable(observation, now=NOW):
                reclaimable.add(observation.run_id)
    return reclaimable, observed


@example(
    specs=(
        RunSpec(GenerationRunStatus.PAUSED, dt.timedelta(0), ()),
        RunSpec(
            GenerationRunStatus.RUNNING,
            dt.timedelta(0),
            (CheckpointStatus.CREATED,),
        ),
        RunSpec(GenerationRunStatus.RUNNING, dt.timedelta(0), ()),
        RunSpec(GenerationRunStatus.RUNNING, None, ()),
    )
)
def _is_paused_with_expired_lease(spec: RunSpec) -> bool:
    """Return whether a spec is a paused run with an expired lease."""
    if spec.status is not GenerationRunStatus.PAUSED:
        return False
    if spec.lease_delta is None:
        return False
    return spec.lease_delta <= dt.timedelta(0)


@settings(
    max_examples=20,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(specs=_specs())
@pytest.mark.asyncio
async def test_sql_reclamation_selects_exactly_domain_reclaimable_runs(
    session_factory: SessionFactory,
    specs: tuple[RunSpec, ...],
) -> None:
    """``fail_expired_leases`` fails exactly the runs ``is_reclaimable`` accepts."""
    factory = session_factory
    current_ids = set(await _seed_specs(factory, specs))
    for spec in specs:
        if _is_paused_with_expired_lease(spec):
            event("paused_with_expired_lease")
        if (
            spec.status is GenerationRunStatus.RUNNING
            and spec.lease_delta == dt.timedelta(0)
        ):
            event("lease_equal_to_instant")
        if CheckpointStatus.CREATED in spec.checkpoint_statuses:
            event("open_checkpoint")
    expected, observed = await _reclaimable_from_reader(factory)
    if expected & current_ids:
        event("non_empty_agreement")
    failed = await reclaim(factory, now=NOW, limit=len(current_ids) + 1)
    failed_ids = {run.id for run in failed}
    assert failed_ids == expected, failed_ids
    assert expected <= observed, expected


@pytest.mark.asyncio
async def test_excluded_shapes_are_not_reclaimed(
    session_factory: SessionFactory,
) -> None:
    """Paused, equal-lease checkpointed shapes pin the agreement edge cases."""
    specs = (
        RunSpec(GenerationRunStatus.PAUSED, dt.timedelta(seconds=-1), ()),
        RunSpec(GenerationRunStatus.RUNNING, dt.timedelta(0), ()),
        RunSpec(
            GenerationRunStatus.RUNNING,
            dt.timedelta(seconds=-1),
            (CheckpointStatus.CREATED,),
        ),
        RunSpec(GenerationRunStatus.RUNNING, dt.timedelta(seconds=-1), ()),
    )
    current_ids = set(await _seed_specs(session_factory, specs))
    expected, _ = await _reclaimable_from_reader(session_factory)
    failed = await reclaim(session_factory, now=NOW, limit=10)
    failed_ids = {run.id for run in failed}
    assert failed_ids == expected, failed_ids
    assert len(failed_ids) == 2, len(failed_ids)
    assert failed_ids <= current_ids, failed_ids
    assert len(expected) == 2, len(expected)

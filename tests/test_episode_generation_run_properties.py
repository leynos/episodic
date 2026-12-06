"""Property tests for episode generation-run selection.

The SQL adapter and the in-memory reference adapter must agree with an
independently written filter/sort/slice/count oracle. The oracle deliberately
applies its filters before pagination, which is what the collection endpoint
promises.
"""

import dataclasses as dc
import datetime as dt
import typing as typ
import uuid

import hypothesis.strategies as st
import pytest
from hypothesis import HealthCheck, example, given, settings

from episodic.canonical.adapters.generation_runs import InMemoryGenerationRunStore
from episodic.canonical.domain import GenerationRun, GenerationRunStatus
from episodic.canonical.generation_run_ports import RunFilters
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from tests.canonical_storage._generation_run_support import (
    GenerationRunFixture,
    make_generation_run,
    persist_generation_run_prerequisites,
)

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    type SessionFactory = async_sessionmaker[AsyncSession]
else:
    type SessionFactory = object

NOW = dt.datetime(2026, 7, 2, 10, 0, tzinfo=dt.UTC)
_ACTORS = ("principal-a", "principal-b")
_STATUSES = (
    GenerationRunStatus.PENDING,
    GenerationRunStatus.RUNNING,
    GenerationRunStatus.PAUSED,
    GenerationRunStatus.SUCCEEDED,
    GenerationRunStatus.FAILED,
    GenerationRunStatus.CANCELLED,
)
_OFFSETS = (0, 1, 2, 3)


@dc.dataclass(frozen=True, slots=True)
class _RunSpec:
    """One generated run's episode slot, actor, status, and creation slot."""

    episode_slot: int
    actor: str
    status: GenerationRunStatus
    created_slot: int


@dc.dataclass(frozen=True, slots=True)
class _PageQuery:
    """One generated collection query."""

    episode_slot: int
    actor: str
    status: GenerationRunStatus | None
    limit: int
    offset: int


def _build_run(spec: _RunSpec, episodes: list[uuid.UUID]) -> GenerationRun:
    """Materialize one run for its slot-based specification."""
    created_at = NOW + dt.timedelta(seconds=spec.created_slot)
    run = make_generation_run(
        GenerationRunFixture(
            episode_id=episodes[spec.episode_slot],
            created_at=created_at,
        )
    )
    return dc.replace(
        run,
        actor=spec.actor,
        status=spec.status,
        ended_at=None if not spec.status.is_terminal() else created_at,
    )


def _ordered_matches(
    runs: list[GenerationRun],
    query: _PageQuery,
    episodes: list[uuid.UUID],
) -> list[GenerationRun]:
    """Return every matching run in the collection's documented order."""
    matching = [
        run
        for run in runs
        if run.episode_id == episodes[query.episode_slot]
        and run.actor == query.actor
        and (query.status is None or run.status is query.status)
    ]
    return sorted(matching, key=lambda run: (run.created_at, run.id))


def _oracle(
    runs: list[GenerationRun],
    query: _PageQuery,
    episodes: list[uuid.UUID],
) -> tuple[list[GenerationRun], int]:
    """Filter, order, slice, then count, as the storage contract requires."""
    ordered = _ordered_matches(runs, query, episodes)
    page = ordered[query.offset : query.offset + query.limit]
    return page, len(ordered)


def _wrong_filter_after_slice(
    runs: list[GenerationRun],
    query: _PageQuery,
    episodes: list[uuid.UUID],
) -> list[GenerationRun]:
    """Deliberately paginate before filtering, to prove the oracle notices."""
    ordered = sorted(runs, key=lambda run: (run.created_at, run.id))
    page = ordered[query.offset : query.offset + query.limit]
    return [run for run in page if run.actor == query.actor]


async def _persist(
    factory: SessionFactory,
    runs: list[GenerationRun],
) -> InMemoryGenerationRunStore:
    """Persist the runs through SQL and through the reference adapter."""
    async with SqlAlchemyUnitOfWork(factory) as uow:
        for run in runs:
            await uow.generation_runs.create_run(run)
        await uow.commit()
    reference = InMemoryGenerationRunStore(time_provider=lambda: NOW)
    for run in runs:
        await reference.create_run(run)
    return reference


async def _sql_results(
    factory: SessionFactory,
    episodes: list[uuid.UUID],
    query: _PageQuery,
) -> tuple[list[GenerationRun], int]:
    """Read one query through the SQL adapter."""
    async with SqlAlchemyUnitOfWork(factory) as uow:
        filters = RunFilters(actor=query.actor, status=query.status)
        page = await uow.generation_runs.list_runs(
            episodes[query.episode_slot],
            filters=filters,
            limit=query.limit,
            offset=query.offset,
        )
        total = await uow.generation_runs.count_runs(
            episodes[query.episode_slot],
            filters=filters,
        )
    return list(page), total


_RUN_SPECS = st.lists(
    st.builds(
        _RunSpec,
        episode_slot=st.integers(min_value=0, max_value=1),
        actor=st.sampled_from(_ACTORS),
        status=st.sampled_from(_STATUSES),
        created_slot=st.integers(min_value=0, max_value=2),
    ),
    min_size=0,
    max_size=6,
)

_PAGE_QUERIES = st.builds(
    _PageQuery,
    episode_slot=st.integers(min_value=0, max_value=1),
    actor=st.sampled_from(_ACTORS),
    status=st.sampled_from((*_STATUSES, None)),
    limit=st.integers(min_value=1, max_value=4),
    offset=st.sampled_from(_OFFSETS),
)


@st.composite
def _collection_case(
    draw: st.DrawFn,
) -> tuple[list[_RunSpec], _PageQuery]:
    """Draw run specs together with one query over their episodes."""
    return draw(_RUN_SPECS), draw(_PAGE_QUERIES)


@pytest.mark.asyncio
@given(case=_collection_case())
# Guarantees a foreign run interleaved before owned runs, so dropping the
# storage-level actor predicate cannot pass by drawing single-actor cases.
@example(
    case=(
        [
            _RunSpec(0, "principal-b", GenerationRunStatus.PENDING, 0),
            _RunSpec(0, "principal-a", GenerationRunStatus.PENDING, 1),
            _RunSpec(0, "principal-a", GenerationRunStatus.FAILED, 1),
        ],
        _PageQuery(0, "principal-a", None, 2, 0),
    )
)
@settings(
    max_examples=10,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
async def test_sql_and_reference_collections_match_the_oracle(
    session_factory: SessionFactory,
    case: tuple[list[_RunSpec], _PageQuery],
) -> None:
    """Both adapters reproduce filter, order, slice, and count semantics."""
    specs, query = case
    episodes = [uuid.uuid7(), uuid.uuid7()]
    runs = [_build_run(spec, episodes) for spec in specs]
    await _assert_collections_match(session_factory, episodes, runs, query)


async def _assert_collections_match(
    session_factory: SessionFactory,
    episodes: list[uuid.UUID],
    runs: list[GenerationRun],
    query: _PageQuery,
) -> None:
    """Compare both adapters with the oracle for one generated query."""
    if runs:
        await persist_generation_run_prerequisites(session_factory, *runs)
    reference = await _persist(session_factory, runs)
    expected_page, expected_total = _oracle(runs, query, episodes)
    page, total = await _sql_results(session_factory, episodes, query)
    filters = RunFilters(actor=query.actor, status=query.status)
    reference_page = await reference.list_runs(
        episodes[query.episode_slot],
        filters=filters,
        limit=query.limit,
        offset=query.offset,
    )
    reference_total = await reference.count_runs(
        episodes[query.episode_slot],
        filters=filters,
    )

    assert page == expected_page, (query, page, expected_page)
    assert total == expected_total, (query, total, expected_total)
    assert list(reference_page) == expected_page, (
        query,
        reference_page,
        expected_page,
    )
    assert reference_total == expected_total, (
        query,
        reference_total,
        expected_total,
    )


def test_oracle_rejects_filter_after_slice_selection() -> None:
    """A filter-after-pagination reference disagrees with the contract."""
    episodes = [uuid.uuid7(), uuid.uuid7()]
    foreign_first = _build_run(
        _RunSpec(
            episode_slot=0,
            actor="principal-b",
            status=GenerationRunStatus.PENDING,
            created_slot=0,
        ),
        episodes,
    )
    owned_later = _build_run(
        _RunSpec(
            episode_slot=0,
            actor="principal-a",
            status=GenerationRunStatus.PENDING,
            created_slot=1,
        ),
        episodes,
    )
    runs = [foreign_first, owned_later]
    query = _PageQuery(
        episode_slot=0,
        actor="principal-a",
        status=None,
        limit=1,
        offset=0,
    )

    expected_page, expected_total = _oracle(runs, query, episodes)

    assert expected_page == [owned_later], expected_page
    assert expected_total == 1, expected_total
    assert _wrong_filter_after_slice(runs, query, episodes) == [], (
        _wrong_filter_after_slice(runs, query, episodes)
    )

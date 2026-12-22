"""Sequence properties for generation-run recovery and fencing.

The state-partition tests pin single-step selectivity, and the real-PostgreSQL
module pins lock contention. This module characterizes the durable state
machine across arbitrary orderings of claim, time, review, terminal write, and
reclamation operations against an independent dictionary model.
"""

import typing as typ

import hypothesis.strategies as st
import pytest
from hypothesis import HealthCheck, event, example, given, settings

from episodic.canonical.domain import GenerationRunStatus
from tests.canonical_storage._generation_run_lease_support import create_runs
from tests.canonical_storage._generation_run_recovery_executor import (
    Executor,
    assert_outcome,
    assert_state_matches,
    clear_generation_state,
)
from tests.canonical_storage._generation_run_recovery_model import (
    Action,
    Advance,
    Claim,
    EndRun,
    OpenCheckpoint,
    Operation,
    Oracle,
    ResolveCheckpoint,
    Sweep,
    TokenChoice,
)
from tests.canonical_storage._generation_run_support import make_generation_run

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    type SessionFactory = async_sessionmaker[AsyncSession]
else:
    type SessionFactory = object

_RUN = st.integers(min_value=0, max_value=2)
_TOKEN = st.integers(min_value=1, max_value=6)
_END_STATUS = st.sampled_from((
    GenerationRunStatus.SUCCEEDED,
    GenerationRunStatus.FAILED,
))
_TOKEN_CHOICE = st.sampled_from(tuple(TokenChoice))


@st.composite
def _operation(draw: st.DrawFn) -> Operation:
    """Draw one operation, weighted towards states the sweep distinguishes."""
    kind = draw(st.integers(min_value=0, max_value=99))
    if kind < 20:
        return Claim(run=draw(_RUN), token=draw(_TOKEN))
    if kind < 45:
        return Advance(minutes=draw(st.integers(min_value=10, max_value=30)))
    if kind < 65:
        return OpenCheckpoint(run=draw(_RUN))
    if kind < 70:
        return ResolveCheckpoint(run=draw(_RUN))
    if kind < 80:
        return EndRun(
            run=draw(_RUN),
            status=draw(_END_STATUS),
            token=draw(_TOKEN_CHOICE),
        )
    return Sweep(
        limit=draw(st.integers(min_value=1, max_value=2)),
        repeat=draw(st.booleans()),
    )


@st.composite
def _other_run(draw: st.DrawFn, first: int) -> int:
    """Draw a run index distinct from ``first``."""
    offset = draw(st.integers(min_value=1, max_value=2))
    return (first + offset) % 3


@st.composite
def _reclaim_scenario(draw: st.DrawFn) -> list[Operation]:
    """Draw a sequence that expires two leases and drains them in slices."""
    first = draw(_RUN)
    second = draw(_other_run(first))
    return [
        Claim(run=first, token=draw(_TOKEN)),
        Claim(run=second, token=draw(_TOKEN)),
        Advance(minutes=draw(st.integers(min_value=10, max_value=30))),
        Sweep(limit=1, repeat=True),
    ]


@st.composite
def _late_write_scenario(draw: st.DrawFn) -> list[Operation]:
    """Draw a sequence ending with a write against a terminal run."""
    run = draw(_RUN)
    token = draw(_TOKEN)
    status = draw(_END_STATUS)
    return [
        Claim(run=run, token=token),
        EndRun(run=run, status=status, token=TokenChoice.RIGHT),
        EndRun(run=run, status=draw(_END_STATUS), token=TokenChoice.RIGHT),
    ]


@st.composite
def _review_scenario(draw: st.DrawFn) -> list[Operation]:
    """Draw a sequence that spares a reviewed run, then reclaims it."""
    first = draw(_RUN)
    second = draw(_other_run(first))
    return [
        Claim(run=first, token=draw(_TOKEN)),
        Advance(minutes=1),
        Claim(run=second, token=draw(_TOKEN)),
        OpenCheckpoint(run=first),
        Advance(minutes=draw(st.integers(min_value=10, max_value=20))),
        Sweep(limit=1),
        ResolveCheckpoint(run=first),
        Sweep(limit=2),
    ]


_OPERATIONS = st.one_of(
    st.lists(_operation(), min_size=1, max_size=12),
    _reclaim_scenario(),
    _late_write_scenario(),
    _review_scenario(),
)

_RECLAIM_EXAMPLE = [
    Claim(run=0, token=1),
    Claim(run=1, token=2),
    Advance(minutes=11),
    Sweep(limit=1, repeat=True),
]
_LATE_WRITE_EXAMPLE = [
    Claim(run=0, token=1),
    EndRun(run=0, status=GenerationRunStatus.SUCCEEDED, token=TokenChoice.RIGHT),
    EndRun(run=0, status=GenerationRunStatus.FAILED, token=TokenChoice.RIGHT),
]
_REVIEWED_EXAMPLE = [
    Claim(run=0, token=1),
    Advance(minutes=1),
    Claim(run=1, token=2),
    OpenCheckpoint(run=0),
    Advance(minutes=11),
    Sweep(limit=1),
    ResolveCheckpoint(run=0),
    Sweep(limit=2),
]


def test_pinned_examples_observe_required_events() -> None:
    """Pinned sequences exercise reclaim, refusal, and review sparing."""
    cases = [
        (_RECLAIM_EXAMPLE, "reclaimed"),
        (_LATE_WRITE_EXAMPLE, "late-write-refused"),
        (_REVIEWED_EXAMPLE, "reviewed-run-spared"),
    ]
    for operations, required in cases:
        runs = [make_generation_run() for _ in range(3)]
        oracle = Oracle(runs)
        for operation in operations:
            oracle.apply(operation)
        assert required in oracle.observed, (
            f"{required} missing for {operations}: {oracle.observed}"
        )


@pytest.mark.asyncio
@example(operations=_RECLAIM_EXAMPLE)
@example(operations=_LATE_WRITE_EXAMPLE)
@example(operations=_REVIEWED_EXAMPLE)
@given(operations=_OPERATIONS)
@settings(
    max_examples=30,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
async def test_recovery_sequence_matches_dictionary_oracle(
    session_factory: SessionFactory,
    operations: list[Operation],
) -> None:
    """Any operation sequence leaves durable state matching the oracle."""
    factory = session_factory
    await clear_generation_state(factory)
    runs = [make_generation_run() for _ in range(3)]
    await create_runs(factory, runs)
    oracle = Oracle(runs)
    executor = Executor(factory, oracle)
    for index, operation in enumerate(operations):
        action: Action = oracle.apply(operation)
        actual = await executor.execute(operation, action)
        assert_outcome(index, operation, actual, action.expected)
    await assert_state_matches(factory, oracle)
    for name in sorted(oracle.observed):
        event(name)

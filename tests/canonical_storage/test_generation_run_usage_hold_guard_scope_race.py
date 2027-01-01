"""Real-PostgreSQL check that a guard only withholds its own draft.

py-pglite serves one connection, so the guard, the persistent keepalive, the
retry workers, and a sweep cannot interleave there. This test runs only when
``EPISODIC_TEST_POSTGRES_DSN`` names a disposable PostgreSQL server.

Run B is retained with storage failing, then run A is launched so the failure
writer's first preservation of A stalls at its row lock under A's hold guard.
The guard must keep re-arming A without stopping the persistent keepalive from
re-arming B: once one hold lifetime has passed since A's claim, the keepalive
must have re-armed B again, and a sweep must skip both runs because B's usage
is still only in memory.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import functools
import typing as typ
import uuid

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.generation.launcher_deadline import LeaseSettings
from tests.canonical_storage import (
    test_generation_run_recovery_failed_preservation_race as failed_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_claim_lifetime_race as claim_lifetime_race,
)
from tests.canonical_storage import (
    test_generation_run_usage_hold_stalled_retry_race as stalled_retry_race,
)
from tests.canonical_storage._postgres_claim_race_support import postgres_factory
from tests.canonical_storage._retained_draft_race_support import (
    _AppendFault,
    _CountingRearmFactory,
    _DraftSpool,
    _retained,
)
from tests.canonical_storage._usage_hold_support import holds_of
from tests.generation_run_launcher_support import prepare_pending_run

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

__all__ = ["postgres_factory"]

_TIMEOUT_SECONDS = 20.0
_LEASE_SECONDS = 2.0
_MARGIN_SECONDS = 1.0
# One hold lifetime after A's claim: the guard's own re-arm interval has run
# at least once, so the keepalive must have re-armed B since then.
_LIFETIME_SECONDS = _LEASE_SECONDS + _MARGIN_SECONDS
# The provider response id carried by the draft_result fixture.
_DRAFT_RESPONSE = "resp-draft-1"


@dc.dataclass(slots=True)
class _GuardScopeCase:
    """Launcher, runs, faults, spool, and counters for the guard-scope test."""

    factory: async_sessionmaker[AsyncSession]
    run_a: uuid.UUID
    run_b: uuid.UUID
    stalled: stalled_retry_race._StalledLock
    rearm_factory: _CountingRearmFactory
    b_at_guard_start: int
    run_launcher: typ.Any
    faults: tuple[failed_race._PreservationFault, _AppendFault]


def _scoped_launcher(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[
    typ.Any,
    stalled_retry_race._StalledLock,
    tuple[failed_race._PreservationFault, _AppendFault],
]:
    """Build the faulted launcher, the lock that stalls run A, and its faults."""
    stalled = stalled_retry_race._StalledLock(uuid.uuid4())
    faults = (failed_race._PreservationFault(), _AppendFault())
    base = stalled_retry_race._ordered_launcher(factory, faults, stalled)
    lease = LeaseSettings(lease_seconds=_LEASE_SECONDS, margin_seconds=_MARGIN_SECONDS)
    return dc.replace(base, lease=lease), stalled, faults


async def _guard_scope_case(
    factory: async_sessionmaker[AsyncSession],
) -> _GuardScopeCase:
    """Retain run B, then launch run A so its first preservation stalls."""
    run_a, _ = await prepare_pending_run(factory)
    run_b = await stalled_retry_race._second_pending_run(factory, run_a)
    run_launcher, stalled, faults = _scoped_launcher(factory)
    stalled.run_id = run_a
    spool = typ.cast("_DraftSpool", run_launcher.usage_spool)
    spool.allowed.add("never")
    usage = run_launcher._retained_usage
    await run_launcher.launch(run_b)
    await asyncio.wait_for(run_launcher.drain(), _TIMEOUT_SECONDS)
    await failed_race._wait_for(
        functools.partial(_retained, usage, run_b),
        description="run B was retained after its failed write",
    )
    await run_launcher.launch(run_a)
    await asyncio.wait_for(stalled.entered.wait(), _TIMEOUT_SECONDS)
    rearm_factory = typ.cast(
        "_CountingRearmFactory",
        holds_of(run_launcher).session_factory,
    )
    b_at_guard_start = rearm_factory.counts.get(run_b, 0)
    return _GuardScopeCase(
        factory,
        run_a,
        run_b,
        stalled,
        rearm_factory,
        b_at_guard_start,
        run_launcher,
        faults,
    )


async def _b_rearmed_while_a_guarded(case: _GuardScopeCase) -> bool:
    """Report whether B was re-armed again after A's guard ran a lifetime."""
    await asyncio.sleep(0)
    (
        started_at,
        _lease_expires_at,
        database_now,
    ) = await claim_lifetime_race._claim_times(case.factory, case.run_a)
    guard_started = started_at + dt.timedelta(seconds=_LIFETIME_SECONDS)
    return (
        database_now > guard_started
        and case.rearm_factory.counts.get(case.run_b, 0) > case.b_at_guard_start
    )


async def _release_and_shut_down(case: _GuardScopeCase) -> None:
    """Restore durable writes, then shut down and wait until both holds go."""
    spool = typ.cast("_DraftSpool", case.run_launcher.usage_spool)
    spool.allowed.update({_DRAFT_RESPONSE, "never"})
    spool.resolve_gate.set()
    for fault in case.faults:
        fault.active = False
    case.stalled.release.set()
    case.rearm_factory.hold.set()
    holds = holds_of(case.run_launcher)
    try:
        for run_id in (case.run_b, case.run_a):
            await failed_race._wait_for(
                functools.partial(failed_race._is_not_held, holds, run_id),
                description=f"run {run_id}'s hold was released",
            )
    finally:
        await asyncio.wait_for(case.run_launcher.shutdown(), _TIMEOUT_SECONDS)
        await holds.drain()


@pytest.mark.asyncio
async def test_guard_does_not_stop_rearming_other_retained_drafts(
    postgres_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A's guard keeps A's hold alive while the keepalive still re-arms B."""
    case = await _guard_scope_case(postgres_factory)
    try:
        await failed_race._wait_for(
            functools.partial(_b_rearmed_while_a_guarded, case),
            description="run B was re-armed by the keepalive while A's guard ran",
        )
        assert case.rearm_factory.owners.get(case.run_a), "A's guard re-armed A"
        report = await asyncio.wait_for(
            failed_race._recovery(case.factory).sweep(), _TIMEOUT_SECONDS
        )
        assert report.reclaimed == 0, report
        status_a, kinds_a = await failed_race._load(case.factory, case.run_a)
        status_b, kinds_b = await failed_race._load(case.factory, case.run_b)
        assert status_a is GenerationRunStatus.RUNNING, (status_a, kinds_a)
        assert status_b is GenerationRunStatus.RUNNING, (status_b, kinds_b)
        assert kinds_b == ["run.started"], kinds_b
        assert not case.rearm_factory.overlapped, "one hold's re-arms overlapped"
    finally:
        await _release_and_shut_down(case)

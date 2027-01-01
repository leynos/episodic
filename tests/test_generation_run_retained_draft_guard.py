"""Unit checks for guards owning a draft's re-arming and retry worker exit.

These tests drive :class:`RetainedDraftUsage` with stubbed preservation and
spool hooks, so they run without a database.
"""

import asyncio
import dataclasses as dc
import typing as typ
import uuid

import pytest

from episodic.canonical.generation_usage_hold_ports import UsageHoldToken
from episodic.generation import retained_draft_spool as spool_module
from episodic.generation import retained_draft_usage as retention
from episodic.generation.launcher_support import BillableDraft, RunClaim
from episodic.generation.retained_draft_usage import (
    RetainedDraft,
    RetainedDraftUsage,
)
from tests.generation_run_launcher_support import NOW, draft_result, valid_tei

if typ.TYPE_CHECKING:
    from episodic.generation.launcher_persistence_runtime import PersistenceRuntime

__all__: tuple[str, ...] = ()


def _retained(run_id: uuid.UUID) -> RetainedDraft:
    """Build a retained draft carrying minimal test collaborators."""
    return RetainedDraft(
        runtime=typ.cast("PersistenceRuntime", object()),
        run_id=run_id,
        billable=BillableDraft(draft_result(valid_tei()), NOW),
        claim=RunClaim(),
        hold=None,
    )


async def _no_spool(runtime: object, retained: RetainedDraft) -> bool:
    """Pretend the draft was spooled without touching persistence."""
    await asyncio.sleep(0)
    del runtime, retained
    return True


@pytest.mark.asyncio
async def test_guard_is_the_only_rearmer_while_it_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The keepalive skips a guarded draft and resumes when the guard exits."""
    run_id = uuid.uuid7()
    rearm_count = 0
    in_guard = False
    keepalive_event = asyncio.Event()
    guard_stalled = asyncio.Event()
    resumed = asyncio.Event()
    release_guard = asyncio.Event()

    async def keep_hold(retained: RetainedDraft) -> bool:
        """Count each re-arm and hold the first one made while guarded."""
        nonlocal rearm_count
        await asyncio.sleep(0)
        rearm_count += 1
        keepalive_event.set()
        if in_guard and not guard_stalled.is_set():
            guard_stalled.set()
            await release_guard.wait()
        elif not in_guard and guard_stalled.is_set():
            resumed.set()
        return True

    monkeypatch.setattr(spool_module, "spool_retained_draft", _no_spool)
    usage = RetainedDraftUsage(
        keep_hold=keep_hold,
        hold_lifetime_seconds=0.04,
        retry_delay_seconds=10.0,
        max_retry_delay_seconds=10.0,
    )
    kept = dc.replace(_retained(run_id), hold=UsageHoldToken(run_id, object()))
    # The draft is retained, so the persistent keepalive already re-arms it;
    # a guard for the same draft must take over that re-arming alone.
    await usage.retain(kept)
    await asyncio.wait_for(keepalive_event.wait(), 1.0)
    keepalive_event.clear()
    in_guard = True
    rearmed_before_guard = rearm_count
    try:
        async with usage.guard_hold(kept):
            try:
                await asyncio.wait_for(guard_stalled.wait(), 1.0)
                # Let the persistent supervisor tick while the guard is stalled.
                await asyncio.sleep(0.15)
                assert rearm_count == rearmed_before_guard + 1, (
                    "the keepalive must yield to the guard's single re-arm"
                )
            finally:
                # Unblock the stalled re-arm so the guard can always exit.
                release_guard.set()
                in_guard = False
        await asyncio.wait_for(resumed.wait(), 1.0)
        assert rearm_count > rearmed_before_guard + 1, (
            "the keepalive resumed after the guard"
        )
    finally:
        release_guard.set()
        await asyncio.wait_for(usage.close(), 1.0)


@dc.dataclass(slots=True)
class _GuardProbe:
    """Counts re-arms per run and holds the first re-arm made under guard."""

    run_a: uuid.UUID
    run_b: uuid.UUID
    in_guard: bool = False
    counts: dict[uuid.UUID, int] = dc.field(default_factory=dict)
    guard_stalled: asyncio.Event = dc.field(default_factory=asyncio.Event)
    release_guard: asyncio.Event = dc.field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        """Start each run's counter at zero."""
        self.counts = {self.run_a: 0, self.run_b: 0}

    async def keep_hold(self, retained: RetainedDraft) -> bool:
        """Count a re-arm and stall A's first re-arm made under guard."""
        await asyncio.sleep(0)
        self.counts[retained.run_id] += 1
        is_a_under_guard = self.in_guard and retained.run_id == self.run_a
        if is_a_under_guard and not self.guard_stalled.is_set():
            self.guard_stalled.set()
            await self.release_guard.wait()
        return True


@pytest.mark.asyncio
async def test_guard_withholds_only_its_own_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A guard withholds only its own draft; other drafts keep re-arming."""
    probe = _GuardProbe(uuid.uuid7(), uuid.uuid7())
    monkeypatch.setattr(spool_module, "spool_retained_draft", _no_spool)
    usage = RetainedDraftUsage(
        keep_hold=probe.keep_hold,
        hold_lifetime_seconds=0.04,
        retry_delay_seconds=10.0,
        max_retry_delay_seconds=10.0,
    )
    kept_a = dc.replace(
        _retained(probe.run_a), hold=UsageHoldToken(probe.run_a, object())
    )
    kept_b = dc.replace(
        _retained(probe.run_b), hold=UsageHoldToken(probe.run_b, object())
    )
    await usage.retain(kept_a)
    await usage.retain(kept_b)
    try:
        await asyncio.wait_for(_wait_for_count(probe.counts, probe.run_b, 1), 1.0)
        probe.in_guard = True
        async with usage.guard_hold(kept_a):
            try:
                await asyncio.wait_for(probe.guard_stalled.wait(), 1.0)
                baseline = probe.counts[probe.run_b]
                await asyncio.wait_for(
                    _wait_for_count(probe.counts, probe.run_b, baseline + 1),
                    1.0,
                )
                assert probe.counts[probe.run_b] > baseline, (
                    "B's own worker re-armed B while A's guard was stalled"
                )
            finally:
                # Unblock the stalled re-arm so the guard can always exit.
                probe.release_guard.set()
                probe.in_guard = False
    finally:
        probe.release_guard.set()
        await asyncio.wait_for(usage.close(), 1.0)


async def _wait_for_count(
    counts: dict[uuid.UUID, int],
    run_id: uuid.UUID,
    target: int,
) -> None:
    """Wait until *run_id* has been re-armed at least *target* times."""
    while counts[run_id] < target:  # ruff: ignore[async-busy-wait]  # Bounded polling of a counter edge with no event seam.
        await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_retry_worker_exits_when_its_own_draft_leaves_retention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A's worker stops once A leaves retention, even while B stays retained."""
    run_a, run_b = uuid.uuid7(), uuid.uuid7()
    preserved: list[uuid.UUID] = []
    b_attempted = asyncio.Event()

    async def fake_preserve(
        runtime: object,
        run_id: uuid.UUID,
        billable: object,
        claim: object,
    ) -> str:
        """Preserve B on its first attempt and leave A retained."""
        del runtime, billable, claim
        await asyncio.sleep(0)
        preserved.append(run_id)
        if run_id == run_b:
            b_attempted.set()
        return "preserved" if run_id == run_b else "exhausted"

    monkeypatch.setattr(retention, "preserve_draft_usage", fake_preserve)
    monkeypatch.setattr(spool_module, "spool_retained_draft", _no_spool)
    usage = RetainedDraftUsage(
        retry_delay_seconds=0.01,
        max_retry_delay_seconds=0.01,
    )
    await usage.retain(_retained(run_a))
    await usage.retain(_retained(run_b))
    worker_a = usage.retry_scheduler.task(run_a)
    worker_b = usage.retry_scheduler.task(run_b)
    assert worker_a is not None, "A must have a retry worker"
    assert worker_b is not None, "B must have a retry worker"

    try:
        await asyncio.wait_for(b_attempted.wait(), 1.0)
        await asyncio.wait_for(_forgotten(usage, run_b), 1.0)
        assert worker_b.done(), "B's worker exits once B leaves retention"
        assert not usage.retry_scheduler.is_running(run_b), (
            "finished workers are forgotten"
        )
        assert not worker_a.done(), "A's worker keeps retrying A"
        assert usage.retry_scheduler.is_running(run_a), (
            "A stays registered while retained"
        )
        assert run_a in preserved, "A's own attempts kept going"
    finally:
        await asyncio.wait_for(usage.close(), 1.0)
    assert worker_a.done(), "closing ends every worker"


async def _forgotten(usage: RetainedDraftUsage, run_id: uuid.UUID) -> bool:
    """Report whether *run_id*'s finished worker was dropped from the registry."""
    for _ in range(100):
        if usage.retry_scheduler.task(run_id) is None:
            return True
        await asyncio.sleep(0.005)
    return False

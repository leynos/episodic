"""Unit checks for hold keepalive re-arming and per-draft retry scheduling."""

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
from tests.generation_run_launcher_support import (
    NOW,
    draft_result,
    valid_tei,
)

if typ.TYPE_CHECKING:
    from episodic.generation.launcher_persistence_runtime import PersistenceRuntime

__all__: tuple[str, ...] = ()


async def _no_spool(runtime: object, retained: RetainedDraft) -> bool:
    """Pretend the draft was spooled without touching persistence."""
    await asyncio.sleep(0)
    del runtime, retained
    return True


def _retained(run_id: uuid.UUID) -> RetainedDraft:
    """Build a retained draft carrying minimal test collaborators."""
    return RetainedDraft(
        runtime=typ.cast("PersistenceRuntime", object()),
        run_id=run_id,
        billable=BillableDraft(draft_result(valid_tei()), NOW),
        claim=RunClaim(),
        hold=None,
    )


@pytest.mark.asyncio
async def test_finished_keepalive_workers_leave_the_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolved drafts' keepalive workers are dropped from the registry."""
    run_ids = [uuid.uuid7() for _ in range(3)]
    preserved: set[uuid.UUID] = set()

    async def fake_preserve(
        runtime: object,
        target: uuid.UUID,
        billable: object,
        claim: object,
    ) -> str:
        """Preserve each draft at once, so its workers finish."""
        del runtime, billable, claim
        await asyncio.sleep(0)
        preserved.add(target)
        return "preserved"

    async def keep_hold(retained: RetainedDraft) -> bool:
        """Accept every re-arm request."""
        await asyncio.sleep(0)
        del retained
        return True

    monkeypatch.setattr(retention, "preserve_draft_usage", fake_preserve)
    monkeypatch.setattr(spool_module, "spool_retained_draft", _no_spool)
    usage = RetainedDraftUsage(
        keep_hold=keep_hold,
        hold_lifetime_seconds=0.03,
        retry_delay_seconds=0.005,
        max_retry_delay_seconds=0.005,
    )
    for run_id in run_ids:
        await usage.retain(
            dc.replace(_retained(run_id), hold=UsageHoldToken(run_id, object()))
        )
    try:
        await asyncio.wait_for(_all_preserved(preserved, run_ids), 1.0)
        assert all(run_id in preserved for run_id in run_ids), preserved
        workers_empty = await asyncio.wait_for(_workers_empty(usage), 1.0)
        assert workers_empty is True, "resolved workers left the registry"
        supervisor_stopped = await asyncio.wait_for(_supervisor_stopped(usage), 1.0)
        assert supervisor_stopped is True, "the drained supervisor stops"
        assert usage._keepalive.worker_run_ids == (), (
            "resolved workers left the registry"
        )
    finally:
        await asyncio.wait_for(usage.close(), 1.0)


async def _all_preserved(
    preserved: set[uuid.UUID],
    run_ids: list[uuid.UUID],
) -> None:
    """Wait until every run's draft has been preserved."""
    while not all(run_id in preserved for run_id in run_ids):  # ruff: ignore[async-busy-wait]  # Bounded polling of a callback-populated set with no event seam.
        await asyncio.sleep(0.005)


async def _workers_empty(usage: RetainedDraftUsage) -> bool:
    """Poll until every draft resolved and the keepalive holds no worker."""
    for _ in range(200):
        if usage.retained_count == 0 and not usage._keepalive.worker_run_ids:
            return True
        await asyncio.sleep(0.005)
    return False


async def _supervisor_stopped(usage: RetainedDraftUsage) -> bool:
    """Poll until the drained keepalive's supervisor has stopped."""
    for _ in range(200):
        if not usage._keepalive.is_running:
            return True
        await asyncio.sleep(0.005)
    return False


async def _worker_present(usage: RetainedDraftUsage, run_id: uuid.UUID) -> bool:
    """Poll until *run_id* has a live keepalive worker."""
    for _ in range(200):
        if run_id in usage._keepalive.worker_run_ids:
            return True
        await asyncio.sleep(0.005)
    return False


@pytest.mark.asyncio
async def test_keepalive_restarts_for_a_draft_retained_after_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later retained draft restarts the supervisor a drained one stopped."""
    first_id, second_id = uuid.uuid7(), uuid.uuid7()
    preserved: set[uuid.UUID] = set()

    async def fake_preserve(
        runtime: object,
        target: uuid.UUID,
        billable: object,
        claim: object,
    ) -> str:
        """Preserve a draft once, or leave the second one for retention."""
        del runtime, billable, claim
        await asyncio.sleep(0)
        if target == second_id:
            return "exhausted"
        preserved.add(target)
        return "preserved"

    async def keep_hold(retained: RetainedDraft) -> bool:
        """Accept every re-arm request."""
        await asyncio.sleep(0)
        del retained
        return True

    monkeypatch.setattr(retention, "preserve_draft_usage", fake_preserve)
    monkeypatch.setattr(spool_module, "spool_retained_draft", _no_spool)
    usage = RetainedDraftUsage(
        keep_hold=keep_hold,
        hold_lifetime_seconds=0.03,
        retry_delay_seconds=0.005,
        max_retry_delay_seconds=0.005,
    )
    try:
        await usage.retain(
            dc.replace(_retained(first_id), hold=UsageHoldToken(first_id, object()))
        )
        await asyncio.wait_for(_all_preserved(preserved, [first_id]), 1.0)
        assert await asyncio.wait_for(_supervisor_stopped(usage), 1.0) is True, (
            "the supervisor stops once no draft remains protected"
        )
        await usage.retain(
            dc.replace(_retained(second_id), hold=UsageHoldToken(second_id, object()))
        )
        assert usage._keepalive.is_running, "retaining a draft restarts the supervisor"
        assert await asyncio.wait_for(_worker_present(usage, second_id), 1.0) is True, (
            "the restarted supervisor re-arms the retained draft"
        )
    finally:
        await asyncio.wait_for(usage.close(), 1.0)


@pytest.mark.asyncio
async def test_retry_loop_rearms_holds_and_caps_its_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held draft is re-armed, and a long retry delay does not block drain."""
    run_id = uuid.uuid7()
    rearmed: list[int] = []
    rearmed_event = asyncio.Event()
    preserved = 0

    async def fake_preserve(
        runtime: object,
        target: uuid.UUID,
        billable: object,
        claim: object,
    ) -> str:
        """Preserve the draft once its delay elapses, ending the worker."""
        nonlocal preserved
        del runtime, target, billable, claim
        await asyncio.sleep(0)
        preserved += 1
        return "preserved"

    async def keep_hold(retained: RetainedDraft) -> bool:
        """Record one hold re-arm."""
        del retained
        await asyncio.sleep(0)
        rearmed.append(preserved)
        rearmed_event.set()
        return True

    monkeypatch.setattr(retention, "preserve_draft_usage", fake_preserve)
    monkeypatch.setattr(spool_module, "spool_retained_draft", _no_spool)
    usage = RetainedDraftUsage(
        keep_hold=keep_hold,
        hold_lifetime_seconds=0.04,
        retry_delay_seconds=10.0,
        max_retry_delay_seconds=10.0,
    )
    draft = dc.replace(_retained(run_id), hold=UsageHoldToken(run_id, object()))
    started_at = asyncio.get_running_loop().time()
    await usage.retain(draft)
    # The keepalive re-arms at a third of the hold lifetime, not the 10 s delay.
    await asyncio.wait_for(rearmed_event.wait(), 1.0)
    assert rearmed, "the keepalive must re-arm the held draft"
    assert preserved == 0, "the first retry waits its delay"
    # Close wakes the worker without waiting out the 10 s delay.
    await asyncio.wait_for(usage.close(), 0.5)
    elapsed = asyncio.get_running_loop().time() - started_at
    assert preserved == 1, "close made the final preservation attempt"
    assert rearmed, "the keepalive must re-arm the held draft"
    assert rearmed == sorted(rearmed), rearmed
    assert elapsed < 1.0, f"close must not wait out the 10 s delay: {elapsed}"


@pytest.mark.asyncio
async def test_failed_or_refused_rearm_reoffers_the_draft_to_the_spool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hold that cannot be kept leaves the draft offered to the spool."""
    run_id = uuid.uuid7()
    rearmed = 0
    spooled = 0
    holding = asyncio.Event()

    async def fake_preserve(
        runtime: object,
        target: uuid.UUID,
        billable: object,
        claim: object,
    ) -> str:
        """Keep the draft retryable until the test releases it."""
        await asyncio.sleep(0)
        del runtime, target, billable, claim
        return "exhausted"

    async def keep_hold(retained: RetainedDraft) -> bool:
        """Raise on the first re-arm and refuse the second one."""
        nonlocal rearmed
        del retained
        await asyncio.sleep(0)
        rearmed += 1
        if rearmed == 1:
            message = "re-arm failed"
            raise RuntimeError(message)
        holding.set()
        return False

    async def counting_spool(runtime: object, retained: RetainedDraft) -> bool:
        """Count each offered spool save without touching persistence."""
        nonlocal spooled
        del runtime, retained
        spooled += 1
        await asyncio.sleep(0)
        return True

    monkeypatch.setattr(retention, "preserve_draft_usage", fake_preserve)
    monkeypatch.setattr(spool_module, "spool_retained_draft", counting_spool)
    usage = RetainedDraftUsage(
        keep_hold=keep_hold,
        hold_lifetime_seconds=0.03,
        retry_delay_seconds=0.01,
        max_retry_delay_seconds=0.01,
    )
    await usage.retain(
        dc.replace(_retained(run_id), hold=UsageHoldToken(run_id, object()))
    )
    await asyncio.wait_for(holding.wait(), 5.0)
    await usage.close()
    assert spooled >= 4, (
        f"the retain, exhausted, failed re-arm, and refused re-arm offers: {spooled}"
    )


@pytest.mark.asyncio
async def test_guarded_draft_is_spooled_when_its_rearm_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused re-arm during initial preservation still offers the draft."""
    run_id = uuid.uuid7()
    refused = asyncio.Event()
    spooled = asyncio.Event()
    preserved_guard = asyncio.Event()
    release_rearm = asyncio.Event()
    saved: list[uuid.UUID] = []

    async def keep_hold(retained: RetainedDraft) -> bool:
        """Refuse the guard's re-arm, stalling any later one until released."""
        del retained
        if release_rearm.is_set() or refused.is_set():
            await release_rearm.wait()
            return True
        await preserved_guard.wait()
        refused.set()
        return False

    async def spool(runtime: object, retained: RetainedDraft) -> bool:
        """Record the spool save of the guarded draft."""
        del runtime
        await asyncio.sleep(0)
        saved.append(retained.run_id)
        spooled.set()
        return True

    monkeypatch.setattr(spool_module, "spool_retained_draft", spool)
    usage = RetainedDraftUsage(keep_hold=keep_hold, hold_lifetime_seconds=0.03)
    draft = dc.replace(_retained(run_id), hold=UsageHoldToken(run_id, object()))
    try:
        async with usage.guard_hold(draft):
            assert usage.has_draft(run_id), "a guarded draft counts as held"
            preserved_guard.set()
            await asyncio.wait_for(refused.wait(), 5.0)
            await asyncio.wait_for(spooled.wait(), 5.0)
            assert saved == [run_id], "the guard's draft was offered to the spool"
            release_rearm.set()
        assert not usage.has_draft(run_id), "the guard stops exposing its draft"
    finally:
        release_rearm.set()
        await usage.close()


@pytest.mark.asyncio
async def test_stalled_retry_of_one_draft_does_not_stop_another_retrying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Draft B keeps retrying and preserves while draft A's retry stalls."""
    first_id, second_id = uuid.uuid7(), uuid.uuid7()
    first_stalled = asyncio.Event()
    second_preserved = asyncio.Event()
    spool_failing = True

    async def fake_preserve(
        runtime: object,
        target: uuid.UUID,
        billable: object,
        claim: object,
    ) -> str:
        """Stall draft A forever; fail draft B until storage recovers."""
        del runtime, billable, claim
        if target == first_id:
            first_stalled.set()
            await asyncio.Event().wait()
        if spool_failing:
            return "exhausted"
        second_preserved.set()
        return "preserved"

    async def flaky_spool(runtime: object, retained: RetainedDraft) -> bool:
        """Fail the spool save while the fault is live."""
        del runtime, retained
        await asyncio.sleep(0)
        return not spool_failing

    monkeypatch.setattr(retention, "preserve_draft_usage", fake_preserve)
    monkeypatch.setattr(spool_module, "spool_retained_draft", flaky_spool)
    usage = RetainedDraftUsage(retry_delay_seconds=0.01, max_retry_delay_seconds=0.01)
    await usage.retain(_retained(first_id))
    await usage.retain(_retained(second_id))
    await asyncio.wait_for(first_stalled.wait(), 5.0)
    spool_failing = False
    await asyncio.wait_for(second_preserved.wait(), 5.0)
    # Draft A's stalled retry still hangs; stop only the loop's final pass
    # by giving close a deadline once draft B has resolved.
    with pytest.raises(TimeoutError):
        await usage.close(deadline_seconds=0.2)

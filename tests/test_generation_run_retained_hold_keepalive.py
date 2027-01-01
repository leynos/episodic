"""Unit checks for the hold keepalive's cancellation shielding."""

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
from episodic.generation.retained_hold_keepalive import HoldKeepalive
from tests.generation_run_launcher_support import NOW, draft_result, valid_tei

if typ.TYPE_CHECKING:
    from episodic.generation.launcher_persistence_runtime import PersistenceRuntime

__all__: tuple[str, ...] = ()


def _retained(run_id: uuid.UUID) -> RetainedDraft:
    """Build a retained draft carrying a hold and minimal collaborators."""
    return RetainedDraft(
        runtime=typ.cast("PersistenceRuntime", object()),
        run_id=run_id,
        billable=BillableDraft(draft_result(valid_tei()), NOW),
        claim=RunClaim(),
        hold=UsageHoldToken(run_id, object()),
    )


@pytest.mark.asyncio
async def test_repeated_cancellation_waits_for_the_in_flight_rearm() -> None:
    """A cancelled keepalive lets its stalled re-arm finish before stopping."""
    run_id = uuid.uuid7()
    entered = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()
    active = True

    async def keep_hold(retained: RetainedDraft) -> bool:
        """Stall the re-arm until the test releases it."""
        del retained
        entered.set()
        await release.wait()
        finished.set()
        return True

    def drafts() -> tuple[RetainedDraft, ...]:
        """Return the one draft while the test keeps it active."""
        return (_retained(run_id),) if active else ()

    keepalive = HoldKeepalive(
        keep_hold=keep_hold,
        lifetime_seconds=0.01,
        drafts=drafts,
        on_refused=lambda _run_id: None,
    )
    keepalive.start()
    try:
        await asyncio.wait_for(entered.wait(), 5.0)
        # The draft's worker task is the one awaiting the stalled re-arm.
        task = keepalive._workers[run_id]
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not finished.is_set(), "the cancellation must not end the re-arm"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5.0)
        assert finished.is_set(), "the in-flight re-arm ran to completion"
    finally:
        active = False
        release.set()
        await keepalive.stop()


@pytest.mark.asyncio
async def test_stalled_initial_spool_offer_does_not_delay_rearming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled first spool save still lets the keepalive re-arm the hold."""
    run_id = uuid.uuid7()
    rearmed = asyncio.Event()
    stalled = asyncio.Event()
    release = asyncio.Event()

    async def never_spool(runtime: object, retained: RetainedDraft) -> bool:
        """Stall the first spool save until the test releases it."""
        del runtime, retained
        stalled.set()
        await release.wait()
        return True

    async def fake_preserve(
        runtime: object,
        target: uuid.UUID,
        billable: object,
        claim: object,
    ) -> str:
        """Accept the draft once the retry loop runs."""
        del runtime, target, billable, claim
        await asyncio.sleep(0)
        return "preserved"

    async def keep_hold(retained: RetainedDraft) -> bool:
        """Record one successful hold re-arm."""
        del retained
        await asyncio.sleep(0)
        rearmed.set()
        return True

    monkeypatch.setattr(retention, "preserve_draft_usage", fake_preserve)
    monkeypatch.setattr(spool_module, "spool_retained_draft", never_spool)
    usage = RetainedDraftUsage(
        keep_hold=keep_hold,
        hold_lifetime_seconds=0.03,
        retry_delay_seconds=0.01,
        max_retry_delay_seconds=0.01,
    )
    retain_task = asyncio.create_task(
        usage.retain(
            dc.replace(_retained(run_id), hold=UsageHoldToken(run_id, object()))
        )
    )
    try:
        await asyncio.wait_for(stalled.wait(), 5.0)
        assert not retain_task.done(), "retain waits on the stalled spool save"
        await asyncio.wait_for(rearmed.wait(), 5.0)
    finally:
        release.set()
        await asyncio.wait_for(retain_task, 5.0)
        await asyncio.wait_for(usage.close(), 5.0)


@pytest.mark.asyncio
async def test_keepalive_keeps_running_after_the_last_draft_is_released() -> None:
    """A draft added after the keepalive saw an empty set is still re-armed."""
    first_id, second_id = uuid.uuid7(), uuid.uuid7()
    rearmed: list[uuid.UUID] = []
    first_rearmed = asyncio.Event()
    second_rearmed = asyncio.Event()
    held: list[RetainedDraft] = [_retained(first_id)]

    async def keep_hold(retained: RetainedDraft) -> bool:
        """Record one re-arm and signal the draft it belongs to."""
        await asyncio.sleep(0)
        rearmed.append(retained.run_id)
        (second_rearmed if retained.run_id == second_id else first_rearmed).set()
        return True

    keepalive = HoldKeepalive(
        keep_hold=keep_hold,
        lifetime_seconds=0.03,
        drafts=lambda: tuple(held),
        on_refused=lambda _run_id: None,
    )
    keepalive.start()
    try:
        await asyncio.wait_for(first_rearmed.wait(), 5.0)
        # The supervisor now sees no drafts for a while; it must not exit.
        held.clear()
        await asyncio.sleep(0.05)
        held.append(_retained(second_id))
        await asyncio.wait_for(second_rearmed.wait(), 5.0)
        assert rearmed.count(second_id) == 1, rearmed
    finally:
        await keepalive.stop()

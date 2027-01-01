"""Unit checks for a draft retained while the keepalive supervisor stops."""

import asyncio
import dataclasses as dc
import typing as typ
import uuid

import pytest

from episodic.canonical.generation_usage_hold_ports import UsageHoldToken
from episodic.generation import retained_draft_spool as spool_module
from episodic.generation import retained_draft_usage as retention
from episodic.generation.retained_draft_keepalive import (
    KeepaliveHooks,
    RetainedDraftKeepalive,
)
from episodic.generation.retained_draft_usage import RetainedDraftUsage
from episodic.generation.retained_hold_keepalive import HoldKeepalive
from tests.test_generation_run_retained_draft_keepalive import _no_spool, _retained

if typ.TYPE_CHECKING:
    from episodic.generation.retained_draft_spool import RetainedDraft

__all__: tuple[str, ...] = ()


def _held(run_id: uuid.UUID) -> RetainedDraft:
    """Return a retained draft fixture carrying a usage hold."""
    return dc.replace(_retained(run_id), hold=UsageHoldToken(run_id, object()))


@pytest.mark.asyncio
async def test_draft_retained_during_the_awaited_stop_is_re_armed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A draft retained while the stop is awaited keeps a live supervisor."""
    first_id, second_id = uuid.uuid7(), uuid.uuid7()
    first_preserved = asyncio.Event()
    stop_entered = asyncio.Event()
    release_stop = asyncio.Event()
    second_rearmed = asyncio.Event()
    rearmed: list[uuid.UUID] = []

    async def fake_preserve(
        runtime: object,
        target: uuid.UUID,
        billable: object,
        claim: object,
    ) -> str:
        """Resolve the first draft and leave the second retained."""
        del runtime, billable, claim
        await asyncio.sleep(0)
        if target == first_id:
            first_preserved.set()
            return "preserved"
        return "exhausted"

    async def keep_hold(draft: RetainedDraft) -> bool:
        """Record each re-arm and signal the second draft's."""
        await asyncio.sleep(0)
        rearmed.append(draft.run_id)
        if draft.run_id == second_id:
            second_rearmed.set()
        return True

    original_stop = HoldKeepalive.stop

    async def blocked_stop(self: HoldKeepalive) -> None:
        """Cancel the supervisor, then wait while a draft is retained."""
        tasks = [self._task, *self._workers.values()]
        active = [task for task in tasks if task is not None and not task.done()]
        for task in active:
            task.cancel()
        stop_entered.set()
        await release_stop.wait()
        if active:
            await asyncio.wait(active)

    monkeypatch.setattr(retention, "preserve_draft_usage", fake_preserve)
    monkeypatch.setattr(spool_module, "spool_retained_draft", _no_spool)
    monkeypatch.setattr(HoldKeepalive, "stop", blocked_stop)
    usage = RetainedDraftUsage(
        keep_hold=keep_hold,
        hold_lifetime_seconds=0.03,
        retry_delay_seconds=0.005,
        max_retry_delay_seconds=0.005,
    )
    try:
        await usage.retain(_held(first_id))
        await asyncio.wait_for(first_preserved.wait(), 1.0)
        await asyncio.wait_for(stop_entered.wait(), 1.0)
        await usage.retain(_held(second_id))
        release_stop.set()
        assert await asyncio.wait_for(second_rearmed.wait(), 1.0), rearmed
        assert usage.retained_count == 1, "the second draft stays retained"
    finally:
        release_stop.set()
        monkeypatch.setattr(HoldKeepalive, "stop", original_stop)
        await asyncio.wait_for(usage.close(), 1.0)


@pytest.mark.asyncio
async def test_stop_if_idle_restarts_when_protection_arrives_during_the_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """stop_if_idle leaves a live supervisor when protection returns during it."""
    protected = False
    stop_entered = asyncio.Event()
    release_stop = asyncio.Event()

    async def keep_hold(retained: object) -> bool:
        """Accept every re-arm request."""
        await asyncio.sleep(0)
        del retained
        return True

    original_stop = HoldKeepalive.stop

    async def blocked_stop(self: HoldKeepalive) -> None:
        """Pause the supervisor's stop until the test releases it."""
        tasks = [self._task, *self._workers.values()]
        active = [task for task in tasks if task is not None and not task.done()]
        for task in active:
            task.cancel()
        stop_entered.set()
        await release_stop.wait()
        if active:
            await asyncio.wait(active)

    monkeypatch.setattr(HoldKeepalive, "stop", blocked_stop)
    keepalive = RetainedDraftKeepalive(
        hooks=KeepaliveHooks(
            keep_hold=keep_hold,
            lifetime_seconds=0.02,
            drafts=lambda: (),
            on_refused=lambda _run_id: None,
        ),
        has_protected=lambda: protected,
    )
    try:
        keepalive.start()
        stop_task = asyncio.create_task(keepalive.stop_if_idle())
        await asyncio.wait_for(stop_entered.wait(), 1.0)
        protected = True
        release_stop.set()
        await asyncio.wait_for(stop_task, 1.0)
        assert keepalive.is_running, (
            "a supervisor is live after stop_if_idle sees a protected draft"
        )
    finally:
        release_stop.set()
        monkeypatch.setattr(HoldKeepalive, "stop", original_stop)
        keepalive.suspend()


@pytest.mark.asyncio
async def test_start_replaces_a_cancelling_supervisor_and_re_arms() -> None:
    """A start while the old supervisor is cancelling reaches a real re-arm."""
    run_id = uuid.uuid7()
    rearmed = asyncio.Event()
    draft = _held(run_id)

    async def keep_hold(retained: RetainedDraft) -> bool:
        """Signal the first re-arm request."""
        await asyncio.sleep(0)
        del retained
        rearmed.set()
        return True

    keepalive = RetainedDraftKeepalive(
        hooks=KeepaliveHooks(
            keep_hold=keep_hold,
            lifetime_seconds=0.02,
            drafts=lambda: (draft,),
            on_refused=lambda _run_id: None,
        ),
        has_protected=lambda: True,
    )
    try:
        keepalive.start()
        keepalive.suspend()
        keepalive.start()
        assert keepalive.is_running, (
            "a start after suspend replaces the supervisor still cancelling"
        )
        assert await asyncio.wait_for(rearmed.wait(), 1.0), (
            "the replacement supervisor re-arms the retained draft"
        )
    finally:
        keepalive.suspend()

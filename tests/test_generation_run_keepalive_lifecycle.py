"""Unit checks for the persistent keepalive's start and stop lifecycle."""

import asyncio
import dataclasses as dc
import typing as typ
import uuid

import pytest

from episodic.canonical.generation_usage_hold_ports import UsageHoldToken
from episodic.generation import retained_draft_spool as spool_module
from episodic.generation import retained_draft_usage as retention
from episodic.generation.retained_draft_usage import RetainedDraftUsage
from tests.test_generation_run_retained_draft_keepalive import _no_spool, _retained

if typ.TYPE_CHECKING:
    from episodic.generation.retained_draft_spool import RetainedDraft

__all__: tuple[str, ...] = ()


def _held(run_id: uuid.UUID) -> RetainedDraft:
    """Return a retained draft fixture carrying a usage hold."""
    return dc.replace(_retained(run_id), hold=UsageHoldToken(run_id, object()))


async def _supervisor_state(usage: RetainedDraftUsage, *, running: bool) -> bool:
    """Poll until the persistent supervisor's state matches *running*."""
    for _ in range(200):
        if usage._keepalive.is_running is running:
            return True
        await asyncio.sleep(0.005)
    return False


async def _refusing_spool(runtime: object, retained: object) -> bool:
    """Report that the spool could not commit the draft."""
    await asyncio.sleep(0)
    del runtime, retained
    return False


@pytest.mark.asyncio
async def test_close_stops_the_supervisor_and_resume_leaves_it_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A close that resolves every draft stops the supervisor; resume stays idle."""
    run_id = uuid.uuid7()
    preserved: list[uuid.UUID] = []

    async def fake_preserve(
        runtime: object,
        target: uuid.UUID,
        billable: object,
        claim: object,
    ) -> str:
        """Preserve the draft on the close pass."""
        del runtime, billable, claim
        await asyncio.sleep(0)
        preserved.append(target)
        return "preserved"

    async def keep_hold(retained: object) -> bool:
        """Accept every re-arm request."""
        await asyncio.sleep(0)
        del retained
        return True

    monkeypatch.setattr(retention, "preserve_draft_usage", fake_preserve)
    monkeypatch.setattr(spool_module, "spool_retained_draft", _no_spool)
    usage = RetainedDraftUsage(
        keep_hold=keep_hold,
        hold_lifetime_seconds=0.03,
        retry_delay_seconds=10.0,
        max_retry_delay_seconds=10.0,
    )
    try:
        await usage.retain(_held(run_id))
        assert await asyncio.wait_for(_supervisor_state(usage, running=True), 1.0), (
            "retaining a draft starts the supervisor"
        )
        await asyncio.wait_for(usage.close(), 5.0)
        assert preserved == [run_id], preserved
        assert usage.retained_count == 0, "the close pass resolved the draft"
        assert await asyncio.wait_for(_supervisor_state(usage, running=False), 1.0), (
            "the drained close stops the supervisor"
        )
        usage.resume()
        await asyncio.sleep(0.05)
        assert not usage._keepalive.is_running, "resume does not restart an idle one"
    finally:
        await asyncio.wait_for(usage.close(), 5.0)


@pytest.mark.asyncio
async def test_close_keeps_the_supervisor_for_an_unresolved_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A close that leaves a draft unresolved keeps the supervisor running."""
    run_id = uuid.uuid7()

    async def exhausted_preserve(
        runtime: object,
        target: uuid.UUID,
        billable: object,
        claim: object,
    ) -> str:
        """Keep preservation failing so the draft stays retained."""
        del runtime, target, billable, claim
        await asyncio.sleep(0)
        return "exhausted"

    async def keep_hold(retained: object) -> bool:
        """Accept every re-arm request."""
        await asyncio.sleep(0)
        del retained
        return True

    monkeypatch.setattr(retention, "preserve_draft_usage", exhausted_preserve)
    monkeypatch.setattr(spool_module, "spool_retained_draft", _refusing_spool)
    usage = RetainedDraftUsage(
        keep_hold=keep_hold,
        hold_lifetime_seconds=0.03,
        retry_delay_seconds=10.0,
        max_retry_delay_seconds=10.0,
    )
    try:
        await usage.retain(_held(run_id))
        await asyncio.wait_for(usage.close(), 5.0)
        assert usage.retained_count == 1, "the unresolved draft stays retained"
        assert usage._keepalive.is_running, "the supervisor keeps guarding it"
    finally:
        usage.stop_background_work()
        await asyncio.wait_for(usage.drain(), 5.0)

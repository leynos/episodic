"""Unit checks for the retained draft usage retry loop."""

import asyncio
import typing as typ
import uuid

import pytest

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
    from contextlib import AbstractAsyncContextManager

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
async def test_retry_loop_keeps_retrying_a_draft_added_during_a_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A draft retained mid-round is retried after the round's snapshot clears."""
    first_id = uuid.uuid7()
    second_id = uuid.uuid7()
    first_round_started = asyncio.Event()
    release_first_round = asyncio.Event()
    preserved: set[uuid.UUID] = set()
    attempts: list[uuid.UUID] = []

    async def fake_preserve(
        runtime: object,
        run_id: uuid.UUID,
        billable: object,
        claim: object,
    ) -> str:
        """Preserve *run_id*, pausing the first attempt at the round boundary."""
        del runtime, billable, claim
        attempts.append(run_id)
        if run_id == first_id and not first_round_started.is_set():
            first_round_started.set()
            await release_first_round.wait()
        if run_id == second_id:
            preserved.add(run_id)
            return "preserved"
        if first_id in preserved:
            return "preserved"
        preserved.add(first_id)
        return "preserved"

    monkeypatch.setattr(retention, "preserve_draft_usage", fake_preserve)
    monkeypatch.setattr(spool_module, "spool_retained_draft", _no_spool)
    usage = RetainedDraftUsage(
        retry_delay_seconds=0.01,
        max_retry_delay_seconds=0.01,
    )
    try:
        await usage.retain(_retained(first_id))
        await asyncio.wait_for(first_round_started.wait(), 5.0)
        await usage.retain(_retained(second_id))
        release_first_round.set()
        deadline = asyncio.get_running_loop().time() + 5.0
        while preserved != {first_id, second_id}:
            if asyncio.get_running_loop().time() >= deadline:
                msg = f"second draft was not retried; attempts={attempts}"
                raise AssertionError(msg)
            await asyncio.sleep(0.01)
        await asyncio.wait_for(usage.drain(), 5.0)
        assert usage.retained_count == 0, "both drafts must be preserved"
    finally:
        await usage.close()


@pytest.mark.asyncio
async def test_close_deadline_bounds_stalled_preservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled final preservation is cut off at the close deadline."""
    run_id = uuid.uuid7()
    stalled = asyncio.Event()
    logged: list[str] = []
    monkeypatch.setattr(
        retention,
        "log_info",
        lambda _logger, message, *args: logged.append(message),
    )

    async def never_preserve(
        runtime: object,
        target: uuid.UUID,
        billable: object,
        claim: object,
    ) -> str:
        """Stall every preservation attempt forever."""
        del runtime, target, billable, claim
        stalled.set()
        await asyncio.Event().wait()
        return "exhausted"

    async def never_spool(runtime: object, retained: RetainedDraft) -> bool:
        """Stall every spool save until the caller's timeout cancels it."""
        del runtime, retained
        stalled.set()
        await asyncio.Event().wait()
        return False

    monkeypatch.setattr(retention, "preserve_draft_usage", never_preserve)
    monkeypatch.setattr(spool_module, "spool_retained_draft", never_spool)
    requested_deadlines: list[float] = []

    def recording_timeout(
        delay: float,
    ) -> AbstractAsyncContextManager[object, bool | None]:
        """Record the close deadline and apply it with the real timeout."""
        requested_deadlines.append(delay)
        return asyncio.timeout(delay)

    usage = RetainedDraftUsage(
        retry_delay_seconds=60.0,
        max_retry_delay_seconds=60.0,
        timeout_factory=recording_timeout,
    )
    usage._retained[run_id] = _retained(run_id)
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(usage.close(deadline_seconds=0.2), 5.0)
    elapsed = loop.time() - started
    assert requested_deadlines == [0.2], requested_deadlines
    assert elapsed < 4.0, f"close outran its deadline: {elapsed:.2f}s"
    assert usage.has_draft(run_id), "the unspooled draft stays retained"
    assert "generation_run_launcher.draft_usage_close_timeout" in logged, logged


@pytest.mark.asyncio
async def test_retain_after_close_keeps_and_spools_the_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancellation write finishing after shutdown still hands its draft off."""
    run_id = uuid.uuid7()
    saved: list[uuid.UUID] = []

    async def record_spool(runtime: object, retained: RetainedDraft) -> bool:
        """Record the spool save and report it committed."""
        del runtime
        await asyncio.sleep(0)
        saved.append(retained.run_id)
        return True

    monkeypatch.setattr(spool_module, "spool_retained_draft", record_spool)
    usage = RetainedDraftUsage()
    await usage.close()
    await usage.retain(_retained(run_id))
    assert saved == [run_id], "a late draft must still be offered to the spool"
    assert usage.has_draft(run_id), "and kept for the caller's hold check"


@pytest.mark.asyncio
async def test_late_draft_gets_a_preservation_loop_after_bounded_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A draft retained after close() still retries once resume() runs."""
    run_id = uuid.uuid7()
    preserved = asyncio.Event()

    async def fake_preserve(
        runtime: object,
        target: uuid.UUID,
        billable: object,
        claim: object,
    ) -> str:
        """Report the late draft preserved once the loop retries it."""
        del runtime, target, billable, claim
        await asyncio.sleep(0)
        preserved.set()
        return "preserved"

    monkeypatch.setattr(retention, "preserve_draft_usage", fake_preserve)
    monkeypatch.setattr(spool_module, "spool_retained_draft", _no_spool)
    usage = RetainedDraftUsage(retry_delay_seconds=0.01, max_retry_delay_seconds=0.01)
    try:
        await usage.close()
        await usage.retain(_retained(run_id))
        # The close stopped the worker; the launcher's restart resumes it.
        usage.resume()
        await asyncio.wait_for(preserved.wait(), 5.0)
        await asyncio.wait_for(usage.drain(), 5.0)
        assert usage.retained_count == 0, "the late draft's loop preserved it"
    finally:
        await usage.close()


@pytest.mark.asyncio
async def test_late_draft_retries_a_failed_spool_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late draft whose first spool save fails is retried by its own loop."""
    run_id = uuid.uuid7()
    saved: list[uuid.UUID] = []
    attempts: list[uuid.UUID] = []

    async def flaky_spool(runtime: object, retained: RetainedDraft) -> bool:
        """Fail the first spool save, then report the retry committed."""
        del runtime
        await asyncio.sleep(0)
        attempts.append(retained.run_id)
        if len(attempts) == 1:
            return False
        saved.append(retained.run_id)
        return True

    async def fake_preserve(
        runtime: object,
        target: uuid.UUID,
        billable: object,
        claim: object,
    ) -> str:
        """Keep preservation failing so the spool retry is the only save."""
        del runtime, target, billable, claim
        await asyncio.sleep(0)
        return "exhausted"

    monkeypatch.setattr(retention, "preserve_draft_usage", fake_preserve)
    monkeypatch.setattr(spool_module, "spool_retained_draft", flaky_spool)
    usage = RetainedDraftUsage(retry_delay_seconds=0.01, max_retry_delay_seconds=0.01)
    try:
        await usage.close()
        await usage.retain(_retained(run_id))
        usage.resume()
        deadline = asyncio.get_running_loop().time() + 5.0
        while saved != [run_id]:
            if asyncio.get_running_loop().time() >= deadline:
                msg = f"late draft's spool save was not retried; {attempts}"
                raise AssertionError(msg)
            await asyncio.sleep(0.01)
        # The spooled draft is confirmed again by the final pass and dropped.
        await asyncio.wait_for(usage.close(), 5.0)
        assert usage.retained_count == 0, "the spooled draft was dropped"
    finally:
        await usage.close()

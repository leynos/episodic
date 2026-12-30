"""Unit checks for the retained draft usage retry loop."""

import asyncio
import typing as typ
import uuid

import pytest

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
    monkeypatch.setattr(retention, "spool_retained_draft", _no_spool)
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

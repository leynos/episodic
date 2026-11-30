"""Deadline behaviour of the checkpoint lock-probe helpers."""

import asyncio

import pytest

from tests.integration._checkpoint_lock_probe import _settle_tasks


@pytest.mark.asyncio
async def test_settle_tasks_reports_a_task_that_delays_cancellation() -> None:
    """A task sleeping on past its cancellation is reported, not hidden."""
    entered = asyncio.Event()

    async def delays_cancellation() -> None:
        """Sleep until cancelled, then delay settlement past the bound."""
        entered.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(3600)

    task = asyncio.create_task(delays_cancellation())
    await entered.wait()

    with pytest.raises(AssertionError, match="remained pending"):
        await _settle_tasks(task, deadline=0.05)

    task.cancel()
    await asyncio.wait({task}, timeout=1.0)
    assert task.cancelled(), "the second cancellation must settle the task"

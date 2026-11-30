"""Deadline behaviour of the checkpoint lock-probe helpers."""

import asyncio

import pytest

from tests.integration._checkpoint_lock_probe import (
    _settle_tasks,
    _wait_for_settlement,
)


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
            await asyncio.sleep(1.0)

    task = asyncio.create_task(delays_cancellation())
    await entered.wait()

    started = asyncio.get_running_loop().time()
    with pytest.raises(AssertionError, match="outlived"):
        await _wait_for_settlement(task, deadline=0.05)
    assert asyncio.get_running_loop().time() - started < 0.5, (
        "settlement observation must not wait for delayed cancellation"
    )

    unsettled: list[asyncio.Task[object]] = []
    with pytest.raises(AssertionError, match="remained pending"):
        await _settle_tasks(task, deadline=0.05, pending_sink=unsettled)

    assert unsettled == [task], unsettled
    task.cancel()
    await asyncio.wait({task}, timeout=1.0)
    assert task.cancelled(), "the second cancellation must settle the task"

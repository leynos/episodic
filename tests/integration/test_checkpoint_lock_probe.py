"""Deadline behaviour of the checkpoint lock-probe helpers.

The tests use a cancellation-resistant coroutine to prove that settlement and
probe observation return at their deadlines, record unfinished tasks for
teardown, and propagate caller cancellation after tracking.
"""

import asyncio
import typing as typ

import pytest

from tests.integration._checkpoint_lock_probe import (
    _settle_tasks,
    _wait_for_settlement,
    _wait_for_waiting_locks,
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


@pytest.mark.asyncio
async def test_wait_for_waiting_locks_reports_a_stalled_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled probe is reported and recorded instead of awaited."""

    async def stalled(engine: object, application_name: str) -> int:
        """Stall on the probe, then delay settlement past the deadline."""
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(1.0)
        return 0

    module = "tests.integration._checkpoint_lock_probe"
    monkeypatch.setattr(f"{module}.LOCK_WAIT_TIMEOUT", 0.05)
    monkeypatch.setattr(f"{module}._waiting_lock_count", stalled)
    unsettled: list[asyncio.Task[object]] = []
    started = asyncio.get_running_loop().time()
    with pytest.raises(AssertionError, match="did not complete"):
        await _wait_for_waiting_locks(
            typ.cast("typ.Any", None), 1, "unused", pending_sink=unsettled
        )
    assert asyncio.get_running_loop().time() - started < 0.5, (
        "a stalled probe must not be awaited"
    )
    assert len(unsettled) == 1, unsettled
    task = unsettled[0]
    task.cancel()
    await asyncio.wait({task}, timeout=2.0)


@pytest.mark.asyncio
async def test_cancelled_caller_leaves_its_probe_tracked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller cancelled while observing a probe leaves it tracked."""
    entered = asyncio.Event()

    async def stalled(engine: object, application_name: str) -> int:
        """Stall on the probe, then delay settlement past the deadline."""
        entered.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(1.0)
        return 0

    module = "tests.integration._checkpoint_lock_probe"
    monkeypatch.setattr(f"{module}._waiting_lock_count", stalled)
    unsettled: list[asyncio.Task[object]] = []
    caller = asyncio.create_task(
        _wait_for_waiting_locks(
            typ.cast("typ.Any", None), 1, "unused", pending_sink=unsettled
        )
    )
    await entered.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert len(unsettled) == 1, unsettled
    probe = unsettled[0]
    assert not probe.done(), "the probe must stay tracked until it settles"
    probe.cancel()
    await asyncio.wait({probe}, timeout=2.0)


@pytest.mark.asyncio
async def test_cancelled_settlement_records_unfinished_tasks() -> None:
    """Cancelling settlement records tasks that have not finished."""
    entered = asyncio.Event()

    async def delays_cancellation() -> None:
        """Sleep until cancelled, then delay settlement by one second."""
        entered.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(1.0)

    task = asyncio.create_task(delays_cancellation())
    await entered.wait()
    unsettled: list[asyncio.Task[object]] = []
    settlement = asyncio.create_task(
        _settle_tasks(task, deadline=5.0, pending_sink=unsettled)
    )
    await asyncio.sleep(0)
    settlement.cancel()
    with pytest.raises(asyncio.CancelledError):
        await settlement
    assert unsettled == [task], unsettled
    task.cancel()
    await asyncio.wait({task}, timeout=2.0)

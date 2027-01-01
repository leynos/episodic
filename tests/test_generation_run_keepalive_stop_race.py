"""Unit checks for a draft retained while the keepalive supervisor stops."""

import asyncio

import pytest

from episodic.generation.retained_draft_keepalive import (
    KeepaliveHooks,
    RetainedDraftKeepalive,
)
from episodic.generation.retained_hold_keepalive import HoldKeepalive

__all__: tuple[str, ...] = ()


@pytest.mark.asyncio
async def test_stop_if_idle_restarts_when_a_draft_is_retained_during_the_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A draft retained while the supervisor stops still gets a live supervisor."""
    protected = True

    async def keep_hold(retained: object) -> bool:
        """Accept every re-arm request."""
        await asyncio.sleep(0)
        del retained
        return True

    keepalive = RetainedDraftKeepalive(
        hooks=KeepaliveHooks(
            keep_hold=keep_hold,
            lifetime_seconds=0.02,
            drafts=lambda: (),
            on_refused=lambda run_id: None,
        ),
        has_protected=lambda: protected,
    )

    async def stop_with_arrival(self: HoldKeepalive) -> None:
        """Retain a draft while the supervisor's stop is awaited."""
        nonlocal protected
        await original_stop(self)
        protected = True

    original_stop = HoldKeepalive.stop
    monkeypatch.setattr(HoldKeepalive, "stop", stop_with_arrival)
    try:
        keepalive.start()
        assert keepalive.is_running, "the supervisor starts for a protected draft"
        protected = False
        await keepalive.stop_if_idle()
        assert keepalive.is_running, (
            "a draft retained during the stop keeps a live supervisor"
        )
    finally:
        keepalive.suspend()


@pytest.mark.asyncio
async def test_start_replaces_a_supervisor_that_is_still_cancelling() -> None:
    """A start request after a suspend does not stay blocked on the dying task."""

    async def keep_hold(retained: object) -> bool:
        """Accept every re-arm request."""
        await asyncio.sleep(0)
        del retained
        return True

    keepalive = RetainedDraftKeepalive(
        hooks=KeepaliveHooks(
            keep_hold=keep_hold,
            lifetime_seconds=0.02,
            drafts=lambda: (),
            on_refused=lambda run_id: None,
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
        await asyncio.sleep(0)
        assert keepalive.is_running, "the replacement supervisor stays alive"
    finally:
        keepalive.suspend()

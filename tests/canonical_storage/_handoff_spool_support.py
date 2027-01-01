"""Spool double for the real-PostgreSQL spool hand-off race tests.

Pauses or fails selected spool operations so a test can hold a provisional
save, an upgrade save, a pricing hand-off save, or a resolution open and let
the test observe the surviving database rows.
"""

import asyncio
import typing as typ

from tests.canonical_storage import (
    test_generation_run_usage_hold_spool_snapshot_race as snapshot_race,
)

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.generation_usage_spool_ports import (
        GenerationUsageSpoolPort,
        UsageSpoolRecord,
    )

__all__ = ["_HandoffSpool"]


class _HandoffSpool:
    """Spool double pausing saves and resolving, and failing selected calls."""

    def __init__(self, inner: GenerationUsageSpoolPort) -> None:
        """Wrap the real SQL spool and start with no saves or resolves."""
        self._inner = inner
        self.pause_snapshots = False
        self.fail_snapshots = False
        self.pause_provisional = False
        self.pause_handoffs = False
        self.fail_handoffs = False
        self.resolve_failures = 0
        self.saves = 0
        self.snapshot_saves = 0
        self.handoff_saves = 0
        self.resolves = 0
        self.snapshot_stalled = asyncio.Event()
        self.release_snapshot = asyncio.Event()
        self.provisional_stalled = asyncio.Event()
        self.release_provisional = asyncio.Event()
        self.handoff_stalled = asyncio.Event()
        self.release_handoff = asyncio.Event()
        self.paused_snapshot_task: asyncio.Task[object] | None = None
        self.paused_handoff_task: asyncio.Task[object] | None = None

    async def save(self, record: UsageSpoolRecord) -> None:
        """Pause or fail snapshot-bearing saves while letting provisional ones pass."""
        self.saves += 1
        has_snapshot = (
            snapshot_race._snapshot_of_payload({"draft_payload": record.draft_payload})
            is not None
        )
        if has_snapshot:
            await self._save_snapshot(record)
            return
        if self.pause_provisional and not self.release_provisional.is_set():
            self.provisional_stalled.set()
            await self.release_provisional.wait()
        await self._inner.save(record)

    async def _save_snapshot(self, record: UsageSpoolRecord) -> None:
        """Pause or fail a snapshot-bearing usage save."""
        self.snapshot_saves += 1
        paused = self.pause_snapshots and self.snapshot_saves == 1
        if paused:
            task = asyncio.current_task()
            if task is not None:
                self.paused_snapshot_task = typ.cast("asyncio.Task[object]", task)
            self.snapshot_stalled.set()
            await self.release_snapshot.wait()
        if self.fail_snapshots and not paused:
            msg = "injected snapshot upgrade save failure"
            raise RuntimeError(msg)
        await self._inner.save(record)

    async def save_handoff(self, record: UsageSpoolRecord) -> None:
        """Pause, fail, or commit the pricing hand-off save."""
        self.handoff_saves += 1
        paused = self.pause_handoffs and self.handoff_saves == 1
        if paused:
            task = asyncio.current_task()
            if task is not None:
                self.paused_handoff_task = typ.cast("asyncio.Task[object]", task)
            self.handoff_stalled.set()
            await self.release_handoff.wait()
        if self.fail_handoffs and not paused:
            msg = "injected pricing hand-off save failure"
            raise RuntimeError(msg)
        await self._inner.save_handoff(record)

    async def resolve(self, run_id: uuid.UUID, provider_response_id: str) -> None:
        """Fail a configured number of resolutions, then delegate."""
        self.resolves += 1
        if self.resolve_failures > 0:
            self.resolve_failures -= 1
            msg = "injected spool resolution failure"
            raise RuntimeError(msg)
        await self._inner.resolve(run_id, provider_response_id)

    async def is_spooled(
        self,
        run_id: uuid.UUID,
        provider_response_id: str,
        *,
        expected: UsageSpoolRecord | None = None,
    ) -> bool:
        """Delegate the committed-row check to the wrapped spool."""
        return await self._inner.is_spooled(
            run_id, provider_response_id, expected=expected
        )

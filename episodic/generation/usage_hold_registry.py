"""One row-lock hold per invocation owner, tracked for release and re-arming.

:class:`HeldRows` is the bookkeeping behind :class:`RunUsageHolds`: every
``(run, owner)`` pair maps to the dedicated row-lock transaction that owner
opened, and a run is held while at least one owner has a row. Owners never
share a transaction, and the registry's own helpers never run SQL: a joining
invocation cannot disturb an existing hold, and a commit that fails on a
lapsed transaction is logged while its connection is discarded. An invocation
re-arms only its own row through :meth:`HeldRows.get` (see
:meth:`RunUsageHolds.rearm`).
"""

import asyncio
import dataclasses as dc
import typing as typ

from episodic.generation.launcher_support import drain_tasks, log_launcher_failure
from episodic.logging import get_logger, log_info

logger = get_logger(__name__)

if typ.TYPE_CHECKING:
    import uuid

    from episodic.generation.usage_hold_row_lock import _RowLockHold


class HeldRows:
    """The open row-lock holds of one registry, keyed by run and owner."""

    def __init__(self) -> None:
        """Start with no holds, no re-arms in flight, and no pending releases."""
        self._owners: dict[uuid.UUID, set[object]] = {}
        self._rows: dict[tuple[uuid.UUID, object], _RowLockHold] = {}
        self._idle: dict[tuple[uuid.UUID, object], list[asyncio.Event]] = {}
        self._locks: set[tuple[uuid.UUID, object]] = set()
        self._release_tasks: set[asyncio.Task[None]] = set()

    def is_held(self, run_id: uuid.UUID) -> bool:
        """Return whether *run_id* currently has an open usage hold."""
        return run_id in self._owners

    def owners_of(self, run_id: uuid.UUID) -> frozenset[object]:
        """Return the owners currently holding *run_id*."""
        return frozenset(self._owners.get(run_id, ()))

    def has_row(self, run_id: uuid.UUID, owner: object) -> bool:
        """Return whether *owner* opened the row-lock hold on *run_id*."""
        return (run_id, owner) in self._rows

    def runs(self) -> tuple[uuid.UUID, ...]:
        """Return every run with at least one open owner."""
        return tuple(self._owners)

    def register(
        self,
        run_id: uuid.UUID,
        owner: object,
        row_hold: _RowLockHold,
    ) -> None:
        """Record *owner*'s new row-lock hold on *run_id*."""
        self._rows[run_id, owner] = row_hold
        self._owners.setdefault(run_id, set()).add(owner)

    def get(self, run_id: uuid.UUID, owner: object) -> _RowLockHold | None:
        """Return *owner*'s row-lock hold on *run_id*, if it is registered."""
        return self._rows.get((run_id, owner))

    def replace(
        self,
        run_id: uuid.UUID,
        owner: object,
        row_hold: _RowLockHold,
    ) -> tuple[bool, _RowLockHold | None]:
        """Swap in a fresh hold and report whether *owner* still owns a row.

        Returns
        -------
        tuple[bool, _RowLockHold | None]
            ``(accepted, stale)``: ``accepted`` is ``False`` when *owner* was
            released while the replacement opened, so the caller must discard
            the fresh hold instead of leaving an untracked row lock; ``stale``
            is the hold the replacement displaces.
        """
        if owner not in self._owners.get(run_id, ()):
            return False, None
        stale = self._rows.get((run_id, owner))
        self._rows[run_id, owner] = row_hold
        return True, stale

    def forget(self, run_id: uuid.UUID, owner: object) -> _RowLockHold | None:
        """Drop *owner*'s registration and return its row-lock hold, if any."""
        owners = self._owners.get(run_id)
        if owners is None or owner not in owners:
            return None
        owners.discard(owner)
        if not owners:
            del self._owners[run_id]
        return self._rows.pop((run_id, owner), None)

    async def wait_idle(self, run_id: uuid.UUID, owner: object) -> None:
        """Wait until no re-arm of *owner*'s hold is in flight."""
        key = (run_id, owner)
        while key in self._locks:
            await self._wait_rearm(key)

    async def enter_rearm_lock(self, run_id: uuid.UUID, owner: object) -> None:
        """Wait for *owner*'s hold to be free, then hold its exclusive lock.

        Re-arming the same hold runs SQL on the hold's own session, which
        cannot be used concurrently. The lock is a flag, not a count: it is
        claimed atomically, so of any number of queued re-arms only one
        proceeds when the previous one leaves, and every other queued re-arm
        waits for it. Other holds' locks are independent and proceed beside it.
        """
        key = (run_id, owner)
        while key in self._locks:
            await self._wait_rearm(key)
        self._locks.add(key)

    async def _wait_rearm(self, key: tuple[uuid.UUID, object]) -> None:
        """Wait until the re-arm lock or an in-flight re-arm of *key* frees."""
        waiter = asyncio.Event()
        self._idle.setdefault(key, []).append(waiter)
        try:
            await waiter.wait()
        finally:
            waiters = self._idle.get(key)
            if waiters is not None and waiter in waiters:
                waiters.remove(waiter)
                if not waiters:
                    del self._idle[key]

    def leave_rearm_lock(self, run_id: uuid.UUID, owner: object) -> None:
        """Release *owner*'s hold lock, waking the re-arms queued behind it."""
        key = (run_id, owner)
        self._locks.discard(key)
        for waiter in self._idle.pop(key, ()):
            waiter.set()

    def schedule_release(
        self,
        run_id: uuid.UUID,
        owner: object,
        row_hold: _RowLockHold,
    ) -> None:
        """Commit *row_hold* after in-flight re-arms, tracked for drain."""
        task = asyncio.create_task(self._release_after_idle(run_id, owner, row_hold))
        self._release_tasks.add(task)
        task.add_done_callback(self._release_tasks.discard)

    async def _release_after_idle(
        self,
        run_id: uuid.UUID,
        owner: object,
        row_hold: _RowLockHold,
    ) -> None:
        """Wait for in-flight re-arms of *owner*, then release *row_hold*."""
        await self.wait_idle(run_id, owner)
        await _release_tracked(run_id, row_hold)

    async def drain(self, *, deadline_seconds: float | None = None) -> None:
        """Await scheduled hold releases, bounding the wait when asked.

        A release still pending at *deadline_seconds* logs
        ``generation_run_launcher.usage_hold_release_timeout`` and is left
        running, not cancelled, so its transaction keeps protecting the row
        until its commit lands or the server-side idle timeout lapses.
        """
        pending = tuple(self._release_tasks)
        if not pending:
            return
        if deadline_seconds is None:
            await drain_tasks(pending)
            return
        _done, still_pending = await asyncio.wait(
            pending,
            timeout=max(0.0, deadline_seconds),
        )
        if still_pending:
            log_info(
                logger,
                "generation_run_launcher.usage_hold_release_timeout pending=%s",
                len(still_pending),
            )


async def _release_tracked(
    run_id: uuid.UUID,
    row_hold: _RowLockHold,
) -> None:
    """Release one hold, logging failures without raising."""
    try:
        await row_hold.release()
    except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # Release is best-effort; the session closes in release.
        _log_hold_failure(run_id, error)


async def _discard_tracked(run_id: uuid.UUID, row_hold: _RowLockHold) -> None:
    """Roll back and close a replaced hold, logging without raising."""
    try:
        await row_hold.discard()
    except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # Discard is best-effort; a replaced hold is already unusable.
        _log_hold_failure(run_id, error)


def _log_hold_failure(run_id: uuid.UUID, error: Exception) -> None:
    """Log one failed usage-hold operation without raising."""
    log_launcher_failure("generation_run_launcher.usage_hold_failed", run_id, error)


@dc.dataclass(eq=False, slots=True, weakref_slot=True)
class LauncherHoldOwner:
    """One launcher invocation's identity; weakly held so shutdown finds its holds."""

    run_id: uuid.UUID


def _owner_key(owner: object) -> object:
    """Return a hashable key for an invocation that may be a mutable object."""
    match owner:
        case None | str() | bytes() | int() | float() | bool() | tuple() | frozenset():
            return owner
        case LauncherHoldOwner():
            return owner
        case _:
            return ("owner", id(owner))


__all__ = ["HeldRows", "LauncherHoldOwner"]

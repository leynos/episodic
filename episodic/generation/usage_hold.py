"""Hold a run's row against reclamation while returned usage is only in memory.

A sweep that acquires the run row after the original ``draft.generated``
transaction rolled back and before the preservation transaction commits would
see no draft event and terminate the run without costing or counting it.

The worker opens one hold on a dedicated session before it claims the run.
While the run is ``pending`` the hold takes ``FOR KEY SHARE`` on its row: the
claim's later ``UPDATE`` stays compatible with it, a sweep's ``FOR UPDATE SKIP
LOCKED`` skips the held row, and the worker's own appends and status
transitions lock the row ``FOR NO KEY UPDATE``, also compatible (a plain ``FOR
UPDATE`` would block the worker against itself). A sweep that already holds
the row makes the guard wait; if it commits a terminal state, no live
``pending`` row remains and holding is refused, so the worker stops before
claiming or spending inference.

The hold is released once the usage is durable. It belongs to the invocation
that took it: :meth:`RunUsageHolds.hold` returns a :class:`UsageHoldToken`,
and a release naming a different token is ignored, so a duplicate invocation
that loses the claim cannot release the owner's hold. An invocation that ends
without returned usage to preserve releases only its own hold. A hold taken
before a failed preservation stays open while the failed invocation retains
its billable draft and retries preservation on a timer. An open hold is
bounded by a server-side ``idle_in_transaction_session_timeout`` derived from
the lease, so a hold that outlives its timeout lapses; the draft's usage is
also kept in a durable spool that recovery replays before reclaiming the run,
so a lapsed hold or a terminated worker never loses the paid call.

Whether a factory can serve a second session is probed on first use, with a
timeout retried at growing deadlines. Repeated timeouts leave the capability
inconclusive rather than caching a serializing answer; a later hold probes
again. A configured factory that cannot establish a hold within the probe
budget is refused, so a run never starts unheld and a sweep can never reclaim
it without costing returned usage. A launcher with no session factory at all
(in-memory and single-session test backends) keeps its inert token.

Holds are kept in a process-wide registry keyed by the session factory they
lock, so the launcher, its failure writer, and every run session it creates
address the same holds for that database. Each invocation owns its hold
through its own owner object, so a duplicate invocation from any launcher can
release only its own ownership; a launcher keeps its invocation owners in a
weak set so its shutdown releases exactly the holds its own invocations
opened. Concurrent first acquisitions reconcile after opening: the later
holder joins the registered hold under its own owner and releases its
redundant transaction. Shutdown bounds its wait for hold commits by
``deadline_seconds``; a commit that outlasts it is logged and left running.
"""

import asyncio
import dataclasses as dc
import typing as typ
import weakref

from episodic.generation.launcher_support import drain_tasks, log_launcher_failure
from episodic.generation.usage_hold_concurrency import (
    _PROBE_SECONDS,
    next_probe_seconds,
    probe_session_concurrency,
)
from episodic.generation.usage_hold_row_lock import _RowLockHold
from episodic.generation.usage_hold_token import UsageHoldToken
from episodic.logging import get_logger, log_info

logger = get_logger(__name__)

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_DEFAULT_HOLD_SECONDS = 960.0
#: Probe attempts made before one hold call gives up without a hold.
_PROBE_ATTEMPTS = 3

#: Process-wide holds keyed by the session factory they were opened on. A weak
#: key lets a disposed factory's registry be collected instead of leaking or
#: handing a later factory with a reused id the dead factory's holds.
_SHARED_HOLDS: weakref.WeakKeyDictionary[
    async_sessionmaker[AsyncSession],
    RunUsageHolds,
] = weakref.WeakKeyDictionary()


def shared_holds(
    session_factory: async_sessionmaker[AsyncSession] | None,
    *,
    ttl_seconds: float | None = None,
) -> RunUsageHolds:
    """Return the holds shared by every component using *session_factory*.

    Parameters
    ----------
    session_factory : async_sessionmaker[AsyncSession] | None
        Session factory for the holds' rows; ``None`` is inert.
    ttl_seconds : float | None
        Lifetime applied to the first registry built for this factory.

    Returns
    -------
    RunUsageHolds
        The shared holds for that factory.
    """
    if session_factory is None:
        return _NO_FACTORY_HOLDS
    shared = _SHARED_HOLDS.get(session_factory)
    if shared is None:
        shared = RunUsageHolds(
            session_factory,
            ttl_seconds=_DEFAULT_HOLD_SECONDS if ttl_seconds is None else ttl_seconds,
            probe_seconds=_PROBE_SECONDS,
        )
        _SHARED_HOLDS[session_factory] = shared
    return shared


class RunUsageHolds:
    """Take and release per-run usage holds on a dedicated transaction."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] | None,
        *,
        ttl_seconds: float = _DEFAULT_HOLD_SECONDS,
        probe_seconds: float = _PROBE_SECONDS,
    ) -> None:
        """Bind the holds to a session factory, or disable them when absent."""
        self._session_factory = session_factory
        self._ttl_seconds = ttl_seconds
        self._probe_seconds = probe_seconds
        self._holds: dict[uuid.UUID, _OwnedHold] = {}
        self._release_tasks: set[asyncio.Task[None]] = set()
        self._is_concurrent = False

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession] | None:
        """The session factory holds open dedicated sessions on, if any."""
        return self._session_factory

    def is_held(self, run_id: uuid.UUID) -> bool:
        """Return whether *run_id* currently has an open usage hold."""
        return run_id in self._holds

    async def hold(
        self,
        run_id: uuid.UUID,
        ttl_seconds: float | None = None,
        *,
        owner: object = None,
    ) -> UsageHoldToken | None:
        """Hold *run_id* against reclamation, refusing once the run ended.

        A duplicate invocation that finds the run held joins the existing
        hold under its own *owner* and releases only its own ownership, never
        the earlier holder's.

        Parameters
        ----------
        run_id : uuid.UUID
            Run to hold.
        ttl_seconds : float | None
            Lifetime of this hold; the registry default when omitted.
            Re-arms the server-side timeout when already held.
        owner : object
            The invocation that owns the hold.

        Returns
        -------
        UsageHoldToken | None
            This invocation's ownership token (or an inert token with no
            session factory), or ``None`` when the run is missing, terminal,
            held by another writer, or no hold could be established.
        """
        factory = self._session_factory
        token = UsageHoldToken(run_id, _owner_key(owner))
        if factory is None:
            return token
        held = self._holds.get(run_id)
        if held is not None:
            return await self._join_hold(held, token, ttl_seconds)
        row_hold = await self._open_row_hold(factory, run_id, ttl_seconds)
        if row_hold is None:
            return None
        held = self._holds.get(run_id)
        if held is not None:
            # Another invocation registered while this one awaited its open:
            # both row locks are compatible, so join the registered hold and
            # release this redundant transaction instead of replacing it.
            self._schedule_release(run_id, row_hold)
            return await self._join_hold(held, token, ttl_seconds)
        self._holds[run_id] = _OwnedHold(row_hold, {token.owner})
        return token

    async def _open_row_hold(
        self,
        factory: async_sessionmaker[AsyncSession],
        run_id: uuid.UUID,
        ttl_seconds: float | None,
    ) -> _RowLockHold | None:
        """Probe concurrency and open a dedicated row-lock hold."""
        if not await self._can_hold(factory):
            return None
        ttl = self._ttl_seconds if ttl_seconds is None else ttl_seconds
        try:
            return await _RowLockHold.open(factory, run_id, ttl)
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # A hold is best-effort and must never fail a paid draft.
            _log_hold_failure(run_id, error)
            return None

    async def _join_hold(
        self,
        held: _OwnedHold,
        token: UsageHoldToken,
        ttl_seconds: float | None,
    ) -> UsageHoldToken | None:
        """Add *token*'s owner to *held* and re-arm its timeout if asked."""
        held.owners.add(token.owner)
        if ttl_seconds is None:
            return token
        try:
            await held.row_hold.set_timeout(ttl_seconds)
        except BaseException as error:
            # A failed re-arm must drop this ownership, even on cancellation.
            row_hold = self._discard(token)
            if row_hold is not None:
                self._schedule_release(token.run_id, row_hold)
            if not isinstance(error, Exception):
                raise
            _log_hold_failure(token.run_id, error)
            return None
        return token

    async def _can_hold(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> bool:
        """Return whether this registry may open holds on *factory*."""
        return await self._sessions_are_concurrent(factory)

    async def _sessions_are_concurrent(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> bool:
        """Decide whether a second session can run while the first is open.

        A timeout is inconclusive and probed again with a longer deadline;
        only a conclusive ``True`` is cached. Exhausting the budget refuses.

        Returns
        -------
        bool
            ``True`` when a second session can run while the first is open.
        """
        if self._is_concurrent:
            return True
        timeout = self._probe_seconds
        for attempt in range(_PROBE_ATTEMPTS):
            is_concurrent = await probe_session_concurrency(factory, timeout)
            if is_concurrent:
                self._is_concurrent = True
                return True
            if attempt + 1 == _PROBE_ATTEMPTS:
                break
            timeout = next_probe_seconds(timeout)
        return False

    def _discard(self, token: UsageHoldToken) -> _RowLockHold | None:
        """Drop *token*'s ownership and return the hold when none remains."""
        owned = self._holds.get(token.run_id)
        if owned is None or token.owner not in owned.owners:
            return None
        owned.owners.discard(token.owner)
        if owned.owners:
            return None
        del self._holds[token.run_id]
        return owned.row_hold

    def _schedule_release(self, run_id: uuid.UUID, row_hold: _RowLockHold) -> None:
        """Commit *row_hold* in the background and track its task for drain."""
        task = asyncio.create_task(_release_tracked(run_id, row_hold))
        self._release_tasks.add(task)
        task.add_done_callback(self._release_tasks.discard)

    async def release(self, token: UsageHoldToken) -> None:
        """Release *token*'s ownership, waiting for the hold's commit once done.

        A token from another invocation or an already released hold is ignored.
        """
        row_hold = self._discard(token)
        if row_hold is not None:
            await _release_tracked(token.run_id, row_hold)

    async def release_nowait(self, token: UsageHoldToken) -> None:
        """Schedule release of *token*'s ownership and return without awaiting.

        Used once usage is durable: the commit runs on the event loop while the
        caller proceeds. A failed release is logged, never raised.
        """
        row_hold = self._discard(token)
        if row_hold is not None:
            self._schedule_release(token.run_id, row_hold)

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

    async def release_owned(
        self,
        owner: object,
        *,
        deadline_seconds: float | None = None,
    ) -> None:
        """Release every hold still owned by *owner* within a bounded wait.

        Shutdown calls this once per invocation owner so it releases only the
        holds its own invocations took. Releases run concurrently; a commit
        still pending at *deadline_seconds* is logged and left running so its
        transaction keeps protecting uncommitted usage.
        """
        key = _owner_key(owner)
        for run_id, owned in tuple(self._holds.items()):
            if key in owned.owners:
                row_hold = self._discard(UsageHoldToken(run_id, key))
                if row_hold is not None:
                    self._schedule_release(run_id, row_hold)
        await self.drain(deadline_seconds=deadline_seconds)


#: Holds shared by every launcher with no session factory; inert.
_NO_FACTORY_HOLDS = RunUsageHolds(None)


def _owner_key(owner: object) -> object:
    """Return a hashable key for an invocation that may be a mutable object."""
    match owner:
        case None | str() | bytes() | int() | float() | bool() | tuple() | frozenset():
            return owner
        case LauncherHoldOwner():
            return owner
        case _:
            return ("owner", id(owner))


@dc.dataclass(eq=False, slots=True, weakref_slot=True)
class LauncherHoldOwner:
    """One launcher invocation's identity; weakly held so shutdown finds its holds."""

    run_id: uuid.UUID


@dc.dataclass(slots=True)
class _OwnedHold:
    """An open row-lock hold and the invocations that own it."""

    row_hold: _RowLockHold
    owners: set[object]


async def _release_tracked(
    run_id: uuid.UUID,
    row_hold: _RowLockHold,
) -> None:
    """Release one hold, logging failures without raising."""
    try:
        await row_hold.release()
    except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # Release is best-effort; the session closes in release.
        _log_hold_failure(run_id, error)


def _log_hold_failure(run_id: uuid.UUID, error: Exception) -> None:
    """Log one failed usage-hold operation without raising."""
    log_launcher_failure("generation_run_launcher.usage_hold_failed", run_id, error)


__all__ = [
    "LauncherHoldOwner",
    "RunUsageHolds",
    "UsageHoldToken",
    "shared_holds",
]

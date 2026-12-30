"""Hold a run's row against reclamation while returned usage is only in memory.

A worker that has just received a paid draft must not let an expired-lease
sweep reclaim its run before the usage is durable. A sweep that acquires the
row lock after the original ``draft.generated`` transaction rolled back and
before the preservation transaction commits would see no draft event and
terminate the run without costing or counting the draft.

The worker opens one hold on a dedicated session in ``initialize`` *before*
it claims the run. While the run is ``pending`` the hold takes ``FOR KEY
SHARE`` on its row: the claim's later ``UPDATE`` stays compatible with it, a
sweep's ``FOR UPDATE SKIP LOCKED`` skips the held row, and the worker's own
appends and status transitions lock the row ``FOR NO KEY UPDATE``, also
compatible (a plain ``FOR UPDATE`` would block the worker against itself). A
sweep that already holds the row makes the guard wait; if it commits a
terminal state, the guard's re-check finds no live ``pending`` row and holding
is refused, so the worker stops before claiming or spending inference.

The hold is released once the usage is durable in the original
``draft.generated`` transaction or in the terminal transaction that costed it.
A hold taken before a failed preservation stays open: the preservation
transaction commits its usage (and any snapshot it selected) under the same
row lock while the hold excludes sweeps, so a retry can still append the usage
and a sweep that follows sees it. An open hold is bounded by a server-side
``idle_in_transaction_session_timeout`` derived from the lease, so an
abandoned hold is terminated on its own and cannot keep paid usage out of
recovery for ever.

Holding needs a second connection that can run while the first is open. The
registry probes once per session factory that a second session answers while
the first is open, and leaves a serializing backend (such as py-pglite's single
WebAssembly backend) unheld: every session there runs in turn on one ordered
backend, so nothing has to be held. A hold that cannot be taken is logged and
ignored: the hold narrows a race window and must never turn a successful
provider response into a failure.

Holds are kept in a process-wide registry keyed by the session factory they
lock, so the launcher, its failure writer, and every run session it creates
address the same holds for that database.
"""

import asyncio
import dataclasses as dc
import typing as typ

import sqlalchemy as sa

from episodic.generation.launcher_support import log_launcher_failure
from episodic.generation.usage_hold_concurrency import sessions_are_concurrent

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import (
        AsyncSession,
        AsyncSessionTransaction,
        async_sessionmaker,
    )

_LOCK_TIMEOUT = "10s"
_PENDING_STATUS = "pending"
_DEFAULT_HOLD_SECONDS = 960.0

#: Process-wide holds keyed by id of the session factory they were opened on.
_SHARED_HOLDS: dict[int, RunUsageHolds] = {}


def shared_holds(
    session_factory: async_sessionmaker[AsyncSession] | None,
    *,
    ttl_seconds: float | None = None,
) -> RunUsageHolds:
    """Return the holds shared by every component using *session_factory*.

    Parameters
    ----------
    session_factory : async_sessionmaker[AsyncSession] | None
        Session factory for the usage holds' rows. ``None`` shares the holds
        of a launcher that has no session factory, which is therefore inert.
    ttl_seconds : float | None
        Maximum lifetime applied to the first registry built for this
        factory; a launcher supplies its lease-derived bound when it takes a
        hold.

    Returns
    -------
    RunUsageHolds
        The shared holds for that factory.
    """
    key = id(session_factory)
    shared = _SHARED_HOLDS.get(key)
    if shared is None or shared.is_closed:
        shared = RunUsageHolds(
            session_factory,
            ttl_seconds=_DEFAULT_HOLD_SECONDS if ttl_seconds is None else ttl_seconds,
        )
        _SHARED_HOLDS[key] = shared
    return shared


class RunUsageHolds:
    """Take and release per-run usage holds on a dedicated transaction."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] | None,
        *,
        ttl_seconds: float = _DEFAULT_HOLD_SECONDS,
    ) -> None:
        """Bind the holds to a session factory, or disable them when absent."""
        self._session_factory = session_factory
        self._ttl_seconds = ttl_seconds
        self._holds: dict[uuid.UUID, _RowLockHold] = {}
        self._release_tasks: set[asyncio.Task[None]] = set()
        self._is_closed = False
        self._is_concurrent: bool | None = None

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession] | None:
        """The session factory holds open dedicated sessions on, if any."""
        return self._session_factory

    @property
    def is_closed(self) -> bool:
        """Whether this registry has been retired by a launcher shutdown."""
        return self._is_closed

    def is_held(self, run_id: uuid.UUID) -> bool:
        """Return whether *run_id* currently has an open usage hold."""
        return run_id in self._holds

    async def hold(
        self,
        run_id: uuid.UUID,
        ttl_seconds: float | None = None,
    ) -> bool:
        """Hold *run_id* against reclamation, refusing once the run ended.

        Parameters
        ----------
        run_id : uuid.UUID
            Run to hold.
        ttl_seconds : float | None
            Maximum lifetime of this hold; the registry default when omitted.
            Re-arms the server-side timeout when the run is already held.

        Returns
        -------
        bool
            ``True`` when the hold is open after this call, already held by
            this registry, or the registry holds no factory or a serializing
            backend that needs no hold. ``False`` when the run is missing,
            already terminal, or held by another writer, or when the hold could
            not be taken: the caller has not spent anything yet and must stop
            rather than run unheld.
        """
        factory = self._session_factory
        if factory is None or not await self._can_hold(factory):
            return True
        if run_id in self._holds:
            if ttl_seconds is not None:
                await self._holds[run_id].set_timeout(ttl_seconds)
            return True
        ttl = self._ttl_seconds if ttl_seconds is None else ttl_seconds
        try:
            row_hold = await _RowLockHold.open(factory, run_id, ttl)
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # A hold is best-effort and must never fail a paid draft.
            log_launcher_failure(
                "generation_run_launcher.usage_hold_failed",
                run_id,
                error,
            )
            return False
        if row_hold is None:
            return False
        self._holds[run_id] = row_hold
        return True

    async def _can_hold(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> bool:
        """Return whether this registry may open holds on *factory*."""
        if self._is_closed:
            return False
        return await self._sessions_are_concurrent(factory)

    async def _sessions_are_concurrent(
        self,
        factory: async_sessionmaker[AsyncSession],
    ) -> bool:
        """Decide once per registry whether a second session can run now.

        A serializing pool would make an open hold wait behind the worker's own
        next transaction, so a backend that cannot serve a second session is
        left unheld; the answer is cached for the registry's life.

        Returns
        -------
        bool
            ``True`` when a second session can run while the first is open.
        """
        if self._is_concurrent is None:
            self._is_concurrent = await sessions_are_concurrent(factory)
        return self._is_concurrent

    async def release(self, run_id: uuid.UUID) -> None:
        """Release *run_id*'s hold if one is held, waiting for the commit."""
        row_hold = self._holds.pop(run_id, None)
        if row_hold is not None:
            await _release_tracked(run_id, row_hold)

    async def release_nowait(self, run_id: uuid.UUID) -> None:
        """Schedule release of *run_id*'s hold and return without awaiting it.

        Used right after the usage becomes durable: the hold's transaction
        commits on the event loop while the caller proceeds to its own next
        step. A failed release is logged, never raised into the caller.
        """
        row_hold = self._holds.pop(run_id, None)
        if row_hold is not None:
            task = asyncio.create_task(_release_tracked(run_id, row_hold))
            self._release_tasks.add(task)
            task.add_done_callback(self._release_tasks.discard)

    async def drain(self) -> None:
        """Await every scheduled hold release."""
        tasks = tuple(self._release_tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def release_all(self) -> None:
        """Release every hold still held and await scheduled releases."""
        for run_id in tuple(self._holds):
            await self.release(run_id)
        await self.drain()

    def close(self) -> None:
        """Stop opening new holds and retire this registry after shutdown."""
        self._is_closed = True
        key = id(self._session_factory)
        if _SHARED_HOLDS.get(key) is self:
            del _SHARED_HOLDS[key]


async def _release_tracked(
    run_id: uuid.UUID,
    row_hold: _RowLockHold,
) -> None:
    """Release one hold, logging failures without raising."""
    try:
        await row_hold.release()
    except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # Release is best-effort; the session closes in release.
        log_launcher_failure("generation_run_launcher.usage_hold_failed", run_id, error)


@dc.dataclass(slots=True)
class _RowLockHold:
    """One open transaction holding ``FOR KEY SHARE`` on a run row."""

    _session: AsyncSession
    _transaction: AsyncSessionTransaction

    @classmethod
    async def open(
        cls,
        session_factory: async_sessionmaker[AsyncSession],
        run_id: uuid.UUID,
        ttl_seconds: float,
    ) -> _RowLockHold | None:
        """Open a transaction and hold a pending run row ``FOR KEY SHARE``.

        The row must still be ``pending`` after the lock is acquired, so a
        claim or a sweep that already won the row refuses the hold.

        Returns
        -------
        _RowLockHold | None
            The open hold, which the caller releases when usage is durable.
            ``None`` when the row is missing, terminal, or no longer pending.
        """
        session = session_factory()
        transaction = await session.begin()
        try:
            await _apply_limits(session, ttl_seconds)
            # The key-share lock conflicts with a sweep's FOR UPDATE (which
            # writes every column, including the primary key), so a sweep that
            # won the row makes this wait until the sweep commits; the row's
            # status is then re-read and a terminal or foreign row is refused.
            guarded = await session.scalar(
                sa.text(
                    "SELECT id FROM generation_runs "
                    "WHERE id = :run_id "
                    "AND status::text = :pending "
                    "FOR KEY SHARE"
                ),
                {"run_id": run_id, "pending": _PENDING_STATUS},
            )
        except BaseException:
            await _abort(session, transaction)
            raise
        if guarded is None:
            await _abort(session, transaction)
            return None
        return cls(session, transaction)

    async def set_timeout(self, ttl_seconds: float) -> None:
        """Re-arm the server-side idle timeout on an open hold."""
        await _apply_limits(self._session, ttl_seconds, lock_timeout=False)

    async def release(self) -> None:
        """Commit the hold transaction and close its session."""
        try:
            await self._transaction.commit()
        finally:
            await self._session.close()


async def _apply_limits(
    session: AsyncSession,
    ttl_seconds: float,
    *,
    lock_timeout: bool = True,
) -> None:
    """Bound the hold transaction's lock wait and idle lifetime."""
    if lock_timeout:
        await session.execute(sa.text(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'"))
    await session.execute(
        sa.text(
            "SET LOCAL idle_in_transaction_session_timeout = "
            f"'{_format_ttl(ttl_seconds)}'"
        )
    )


async def _abort(session: AsyncSession, transaction: AsyncSessionTransaction) -> None:
    """Roll back and close a hold that failed to open."""
    try:
        await transaction.rollback()
    finally:
        await session.close()


def _format_ttl(ttl_seconds: float) -> str:
    """Render a hold lifetime as a millisecond PostgreSQL interval string."""
    millis = max(1, int(ttl_seconds * 1000))
    return f"{millis}ms"


__all__ = ["RunUsageHolds", "shared_holds"]

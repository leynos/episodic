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
the lease, so an abandoned hold cannot keep paid usage out of recovery for
ever.

A serializing backend (such as py-pglite's single WebAssembly backend) cannot
run a second session while a hold is open, so it is left unheld. Whether a
factory can serve a second session is probed on first use, with a timeout
retried once at a longer deadline before the backend is treated as
serializing. A hold that cannot be taken is logged and ignored: the hold
narrows a race window and must never turn a successful provider response into
a failure.

Holds are kept in a process-wide registry keyed by the session factory they
lock, so the launcher, its failure writer, and every run session it creates
address the same holds for that database.
"""

import asyncio
import dataclasses as dc
import typing as typ

from episodic.generation.launcher_support import drain_tasks, log_launcher_failure
from episodic.generation.usage_hold_concurrency import (
    _PROBE_SECONDS,
    next_probe_seconds,
    probe_session_concurrency,
)
from episodic.generation.usage_hold_row_lock import _RowLockHold
from episodic.generation.usage_hold_token import UsageHoldToken

if typ.TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_DEFAULT_HOLD_SECONDS = 960.0
_UNREACHABLE_PROBE_SECONDS = 300.0
#: Probe attempts before a repeatedly timing-out factory is confirmed serializing.
_PROBE_ATTEMPTS = 2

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
            probe_seconds=(
                _UNREACHABLE_PROBE_SECONDS
                if session_factory is None
                else _PROBE_SECONDS
            ),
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
        probe_seconds: float = _PROBE_SECONDS,
    ) -> None:
        """Bind the holds to a session factory, or disable them when absent."""
        self._session_factory = session_factory
        self._ttl_seconds = ttl_seconds
        self._probe_seconds = probe_seconds
        self._holds: dict[uuid.UUID, _OwnedHold] = {}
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
        *,
        owner: object = None,
    ) -> UsageHoldToken | None:
        """Hold *run_id* against reclamation, refusing once the run ended.

        A duplicate invocation that finds the run already held joins the
        existing hold under its own *owner* and can release only its own
        ownership, never the earlier holder's; a caller without *owner* owns
        a hold only through the default sentinel.

        Parameters
        ----------
        run_id : uuid.UUID
            Run to hold.
        ttl_seconds : float | None
            Maximum lifetime of this hold; the registry default when omitted.
            Re-arms the server-side timeout when the run is already held.
        owner : object
            The invocation that owns the hold.

        Returns
        -------
        UsageHoldToken | None
            The token naming this invocation's ownership when the hold is
            open, or the registry holds no factory or a serializing backend.
            ``None`` when the run is missing, terminal, held by another
            writer, or the hold could not be taken.
        """
        factory = self._session_factory
        token = UsageHoldToken(run_id, _owner_key(owner))
        if factory is None or not await self._can_hold(factory):
            return token
        if run_id in self._holds:
            held = self._holds[run_id]
            if ttl_seconds is not None:
                await held.row_hold.set_timeout(ttl_seconds)
            held.owners.add(token.owner)
            return token
        ttl = self._ttl_seconds if ttl_seconds is None else ttl_seconds
        try:
            row_hold = await _RowLockHold.open(factory, run_id, ttl)
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # A hold is best-effort and must never fail a paid draft.
            log_launcher_failure(
                "generation_run_launcher.usage_hold_failed",
                run_id,
                error,
            )
            return None
        if row_hold is None:
            return None
        self._holds[run_id] = _OwnedHold(row_hold, {token.owner})
        return token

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
        """Decide whether a second session can run while the first is open.

        A serializing pool would make an open hold wait behind the worker's own
        next transaction, so a backend that cannot serve a second session is
        left unheld. A timeout is inconclusive and probed again with a longer
        deadline; only repeated timeouts confirm a serializing backend, and the
        conclusive answer is cached for the registry's life.

        Returns
        -------
        bool
            ``True`` when a second session can run while the first is open.
        """
        if self._is_concurrent is not None:
            return self._is_concurrent
        timeout = self._probe_seconds
        for attempt in range(_PROBE_ATTEMPTS):
            is_concurrent = await probe_session_concurrency(factory, timeout)
            if is_concurrent is not None:
                self._is_concurrent = is_concurrent
                return is_concurrent
            if attempt + 1 == _PROBE_ATTEMPTS:
                break
            timeout = next_probe_seconds(timeout)
        # Every attempt timed out: a serializing backend always does, and
        # retrying any longer would treat a genuinely serializing database as
        # usable. Pool contention on a concurrent server clears within the
        # longer second deadline.
        self._is_concurrent = False
        return False

    def _discard(self, token: UsageHoldToken) -> _RowLockHold | None:
        """Drop *token*'s ownership and return the hold when none remains."""
        owned = self._holds.get(token.run_id)
        if owned is None:
            return None
        is_owner = token.is_forced or token.owner in owned.owners
        if not is_owner:
            return None
        owned.owners.discard(token.owner)
        if owned.owners and not token.is_forced:
            return None
        del self._holds[token.run_id]
        return owned.row_hold

    async def release(self, token: UsageHoldToken) -> None:
        """Release *token*'s ownership, waiting for the hold's commit once done.

        A token from another invocation, or for a hold that was already
        released, is ignored.
        """
        row_hold = self._discard(token)
        if row_hold is not None:
            await _release_tracked(token.run_id, row_hold)

    async def release_nowait(self, token: UsageHoldToken) -> None:
        """Schedule release of *token*'s ownership and return without awaiting.

        Used right after the usage becomes durable: the hold's transaction
        commits on the event loop while the caller proceeds to its own next
        step. A failed release is logged, never raised into the caller.
        """
        row_hold = self._discard(token)
        if row_hold is not None:
            task = asyncio.create_task(_release_tracked(token.run_id, row_hold))
            self._release_tasks.add(task)
            task.add_done_callback(self._release_tasks.discard)

    async def drain(self) -> None:
        """Await every scheduled hold release."""
        await drain_tasks(tuple(self._release_tasks))

    async def release_all(self) -> None:
        """Release every hold still held and await scheduled releases."""
        for run_id in tuple(self._holds):
            await self.release(
                UsageHoldToken(run_id, None, is_forced=True),
            )
        await self.drain()

    def close(self) -> None:
        """Stop opening new holds and retire this registry after shutdown."""
        self._is_closed = True
        key = id(self._session_factory)
        if _SHARED_HOLDS.get(key) is self:
            del _SHARED_HOLDS[key]


def _owner_key(owner: object) -> object:
    """Return a hashable key for an invocation that may be a mutable object."""
    match owner:
        case None | str() | bytes() | int() | float() | bool() | tuple() | frozenset():
            return owner
        case _:
            return ("owner", id(owner))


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
        log_launcher_failure("generation_run_launcher.usage_hold_failed", run_id, error)


__all__ = ["RunUsageHolds", "UsageHoldToken", "shared_holds"]

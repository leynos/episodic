"""Per-invocation usage holds that keep a paid run out of reclamation.

A generation run's returned usage is billable the moment the provider answers,
yet it is durable only once the draft event or the usage spool commits. A usage
hold keeps a sweep from reclaiming the run in between: a dedicated session
opens a transaction and locks the pending run row ``FOR KEY SHARE``, and stays
open until the invocation releases it or its server-side
``idle_in_transaction_session_timeout`` lapses.

Every invocation owns its hold through a :class:`UsageHoldToken` carrying the
owner that took it, and only a token carrying the same owner releases that
hold. A duplicate invocation that finds the run already held takes its own
row-lock transaction under its own lifetime rather than sharing the earlier
holder's: the first holder may have stalled before claiming, so its hold can
lapse while the duplicate owns the run. Each invocation therefore gets
protection for its own full lease plus margin, and the transactions are
isolated, so one invocation's cancellation or commit never touches another's
connection or row lock.

An invocation takes its hold before the claim, while the row is still
``pending``, but the lease that covers its execution starts when the claim
commits. :meth:`RunUsageHolds.rearm` is called by that invocation on its own
hold immediately before it claims: it re-arms the hold's server-side
``idle_in_transaction_session_timeout`` to the full lease plus margin, so a
slow pre-claim step cannot leave the hold expiring before the lease does. If
the hold already lapsed, a fresh hold replaces it while the row is still
``pending``; if that fails the invocation does not claim, because a claimant
without a live hold could let a sweep reclaim usage it has not yet made
durable.

A hold taken before a failed preservation stays open while the failed invocation
retains its billable draft and retries preservation on a timer. An open hold is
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
opened. Shutdown bounds its wait for hold commits by ``deadline_seconds``; a
commit that outlasts it is logged and left running.
"""

import dataclasses as dc
import typing as typ
import weakref

from episodic.generation.launcher_support import log_launcher_failure
from episodic.generation.usage_hold_concurrency import (
    _PROBE_SECONDS,
    next_probe_seconds,
    probe_session_concurrency,
)
from episodic.generation.usage_hold_registry import HeldRows
from episodic.generation.usage_hold_row_lock import _RowLockHold
from episodic.generation.usage_hold_token import UsageHoldToken
from episodic.logging import get_logger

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
    probe_seconds: float | None = None,
) -> RunUsageHolds:
    """Return the holds shared by every component using *session_factory*.

    Parameters
    ----------
    session_factory : async_sessionmaker[AsyncSession] | None
        Session factory for the holds' rows; ``None`` is inert.
    ttl_seconds : float | None
        Lifetime applied to the first registry built for this factory.
    probe_seconds : float | None
        Deadline for each concurrency-probe attempt applied to the first
        registry built for this factory.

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
            probe_seconds=_PROBE_SECONDS if probe_seconds is None else probe_seconds,
        )
        _SHARED_HOLDS[session_factory] = shared
    return shared


class RunUsageHolds:
    """Take and release per-run usage holds on dedicated transactions."""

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
        self._rows = HeldRows()
        self._is_concurrent = False

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession] | None:
        """The session factory holds open dedicated sessions on, if any."""
        return self._session_factory

    @property
    def rows(self) -> HeldRows:
        """The per-owner row bookkeeping behind this registry."""
        return self._rows

    def is_held(self, run_id: uuid.UUID) -> bool:
        """Return whether *run_id* currently has an open usage hold."""
        return run_id in self._rows.runs()

    def owners_of(self, run_id: uuid.UUID) -> frozenset[object]:
        """Return the owners currently holding *run_id*."""
        return frozenset(self._rows.owners_of(run_id))

    async def hold(
        self,
        run_id: uuid.UUID,
        ttl_seconds: float | None = None,
        *,
        owner: object = None,
    ) -> UsageHoldToken | None:
        """Hold *run_id* against reclamation, refusing once the run ended.

        Every invocation takes its own row-lock transaction under its own
        *owner* and lifetime, so a later claimant is protected for its own
        full lease even when an earlier holder's transaction has already
        lapsed.

        Parameters
        ----------
        run_id : uuid.UUID
            Run to hold.
        ttl_seconds : float | None
            Lifetime of the hold this call opens; the registry default when
            omitted.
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
        if self._rows.has_row(run_id, token.owner):
            # The same invocation asked again: its open hold still guards it.
            return token
        row_hold = await self._open_row_hold(factory, run_id, ttl_seconds)
        if row_hold is None:
            return None
        self._rows.register(run_id, token.owner, row_hold)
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

    async def rearm(
        self,
        token: UsageHoldToken,
        ttl_seconds: float | None = None,
    ) -> bool:
        """Re-arm *token*'s own hold to *ttl_seconds* from now.

        Only the invocation that owns *token* calls this on its own hold, right
        before it claims; a joining invocation never runs SQL on another
        owner's session. A hold whose server-side idle timeout already lapsed
        is replaced by a fresh one while the row is still ``pending``.

        Parameters
        ----------
        token : UsageHoldToken
            Ownership token of the hold to re-arm.
        ttl_seconds : float | None
            Lifetime from now; the registry default when omitted.

        Returns
        -------
        bool
            ``True`` when the hold now covers *ttl_seconds* from now; ``False``
            when this registry has no hold for *token* or a lapsed hold could
            not be replaced.
        """
        row_hold = self._rows.get(token.run_id, token.owner)
        if row_hold is None:
            return self._session_factory is None
        ttl = self._ttl_seconds if ttl_seconds is None else ttl_seconds
        try:
            await row_hold.set_timeout(ttl)
        except Exception as error:  # ruff: ignore[catch-exception-or-base-exception]  # A lapsed hold is replaced below.
            return await self._replace_lapsed(token, ttl, error)
        return True

    async def _replace_lapsed(
        self, token: UsageHoldToken, ttl_seconds: float, error: Exception
    ) -> bool:
        """Replace a hold whose idle timeout lapsed on the server."""
        _log_hold_failure(token.run_id, error)
        factory = self._session_factory
        if factory is None:
            return False
        replacement = await self._open_row_hold(factory, token.run_id, ttl_seconds)
        if replacement is None:
            return False
        self._rows.replace(token.run_id, token.owner, replacement)
        return True

    async def release(self, token: UsageHoldToken) -> None:
        """Release *token*'s ownership, waiting for the hold's commit once done.

        A token from another invocation or an already released hold is ignored.
        """
        row_hold = self._rows.forget(token.run_id, token.owner)
        if row_hold is not None:
            await _release_tracked(token.run_id, row_hold)

    async def release_nowait(self, token: UsageHoldToken) -> None:
        """Schedule release of *token*'s ownership and return without awaiting.

        Used once usage is durable: the commit runs on the event loop while the
        caller proceeds. A failed release is logged, never raised.
        """
        row_hold = self._rows.forget(token.run_id, token.owner)
        if row_hold is not None:
            self._rows.schedule_release(token.run_id, row_hold)

    async def drain(self, *, deadline_seconds: float | None = None) -> None:
        """Await scheduled hold releases, bounding the wait when asked.

        A release still pending at *deadline_seconds* logs
        ``generation_run_launcher.usage_hold_release_timeout`` and is left
        running, not cancelled, so its transaction keeps protecting the row
        until its commit lands or the server-side idle timeout lapses.
        """
        await self._rows.drain(deadline_seconds=deadline_seconds)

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
        for run_id in self._rows.runs():
            row_hold = self._rows.forget(run_id, key)
            if row_hold is not None:
                self._rows.schedule_release(run_id, row_hold)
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

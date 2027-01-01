"""Port for per-run usage holds that keep returned usage out of reclamation.

A generation run's returned usage is billable the moment the provider answers,
yet it is durable only once the draft event or usage spool commits. The usage
hold port expresses that domain guarantee directly: a held run is not
reclaimable until the hold is released or its lifetime expires. Holds are per
invocation: only the token carrying the same owner can re-arm or release that
hold, and a duplicate invocation holds its own transaction rather than sharing
another's.

The port carries no persistence mechanism. Storage adapters decide how a hold
is represented and how its lifetime is enforced, while application code
depends only on the operations and on :class:`InertUsageHolds` for backends
with no durable hold storage.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import uuid


@dc.dataclass(frozen=True, slots=True)
class UsageHoldToken:
    """Identify one invocation's ownership of a run's usage hold.

    Attributes
    ----------
    run_id : uuid.UUID
        The run the hold covers.
    owner : object
        The ownership key naming the invocation that took or reused the hold.
        Two tokens with the same owner and run compare equal; another
        invocation's token never does.
    """

    run_id: uuid.UUID
    owner: object = dc.field(repr=False)


def owner_key(owner: object) -> object:
    """Return a hashable key naming an invocation owner.

    Parameters
    ----------
    owner : object
        Invocation owner, which may be a string, a weak-referenceable owner
        object, or an unhashable value.

    Returns
    -------
    object
        Hashable key that distinguishes owners by identity when they cannot
        be used as dictionary keys directly.
    """
    try:
        hash(owner)
    except TypeError:
        return ("owner", id(owner))
    return owner


class UsageHoldPort(typ.Protocol):
    """Domain port for holds that make a run non-reclaimable while usage is live.

    A held run is not reclaimable until its hold is released or its lifetime
    expires. Implementations may keep per-invocation holds open in storage;
    releases are idempotent and only the owning token affects that owner's
    hold.
    """

    async def acquire(
        self,
        run_id: uuid.UUID,
        ttl_seconds: float | None = None,
        *,
        owner: object = None,
    ) -> UsageHoldToken | None:
        """Hold *run_id* against reclamation until released or expired.

        Parameters
        ----------
        run_id : uuid.UUID
            Run to hold.
        ttl_seconds : float | None
            Lifetime of the hold this call opens; the adapter default when
            omitted.
        owner : object
            The invocation that owns the hold.

        Returns
        -------
        UsageHoldToken | None
            This invocation's ownership token, or ``None`` when the run is
            missing, terminal, held by another writer, or no hold could be
            established.
        """
        ...

    async def rearm(
        self,
        hold: UsageHoldToken,
        ttl_seconds: float | None = None,
        *,
        claim_proof: uuid.UUID | None = None,
    ) -> bool:
        """Re-arm *hold* to *ttl_seconds* from now.

        Parameters
        ----------
        hold : UsageHoldToken
            This invocation's ownership token.
        ttl_seconds : float | None
            New lifetime from now; the adapter default when omitted.
        claim_proof : uuid.UUID | None
            Claim proof accepted when replacing a lapsed hold on the
            invocation's own unexpired running row.

        Returns
        -------
        bool
            ``True`` when the hold now covers *ttl_seconds* from now.
        """
        ...

    async def release(
        self,
        hold: UsageHoldToken,
    ) -> None:
        """Release *hold* and wait for the release to settle.

        Parameters
        ----------
        hold : UsageHoldToken
            Ownership token to release; a token from another invocation or an
            already released hold is ignored.
        """
        ...

    async def release_nowait(
        self,
        hold: UsageHoldToken,
    ) -> None:
        """Schedule release of *hold* without waiting for it.

        Parameters
        ----------
        hold : UsageHoldToken
            Ownership token to release asynchronously.
        """
        ...

    async def drain(
        self,
        *,
        deadline_seconds: float | None = None,
    ) -> None:
        """Await scheduled releases, bounding the wait when asked.

        Parameters
        ----------
        deadline_seconds : float | None
            Maximum time to wait for pending releases; unbounded when
            ``None``.
        """
        ...

    async def release_owned(
        self,
        owner: object,
        *,
        deadline_seconds: float | None = None,
    ) -> None:
        """Release every hold still owned by *owner* within a bounded wait.

        Parameters
        ----------
        owner : object
            Invocation owner whose holds are released.
        deadline_seconds : float | None
            Maximum time to wait for pending releases; unbounded when
            ``None``.
        """
        ...

    def is_held(
        self,
        run_id: uuid.UUID,
    ) -> bool:
        """Return whether *run_id* currently has an open usage hold.

        Parameters
        ----------
        run_id : uuid.UUID
            Run to check.

        Returns
        -------
        bool
            ``True`` while at least one invocation holds the run.
        """
        ...

    def owners_of(
        self,
        run_id: uuid.UUID,
    ) -> frozenset[object]:
        """Return the owners currently holding *run_id*.

        Parameters
        ----------
        run_id : uuid.UUID
            Run whose owners are queried.

        Returns
        -------
        frozenset[object]
            Ownership keys with an open hold on the run.
        """
        ...


class InertUsageHolds:
    """Inert usage holds for backends without durable hold storage.

    Acquiring returns an inert token, re-arming always succeeds, and releases
    are no-ops, so in-memory and single-session test backends need no hold
    storage while the launcher still uses the same port.
    """

    async def acquire(  # ruff: ignore[unused-self] - must match the usage-hold port's instance methods.
        self,
        run_id: uuid.UUID,
        ttl_seconds: float | None = None,
        *,
        owner: object = None,
    ) -> UsageHoldToken | None:
        """Return an inert ownership token without holding anything.

        Parameters
        ----------
        run_id : uuid.UUID
            Run the token names.
        ttl_seconds : float | None
            Ignored by inert holds.
        owner : object
            Invocation owning the token.

        Returns
        -------
        UsageHoldToken | None
            Inert token naming the run and normalized owner.
        """
        _ = ttl_seconds
        return UsageHoldToken(run_id, owner_key(owner))

    async def rearm(  # ruff: ignore[unused-self] - must match the usage-hold port's instance methods.
        self,
        hold: UsageHoldToken,
        ttl_seconds: float | None = None,
        *,
        claim_proof: uuid.UUID | None = None,
    ) -> bool:
        """Report an inert hold as covering its lifetime.

        Parameters
        ----------
        hold : UsageHoldToken
            Inert ownership token.
        ttl_seconds : float | None
            Ignored by inert holds.
        claim_proof : uuid.UUID | None
            Ignored by inert holds.

        Returns
        -------
        bool
            Always ``True``.
        """
        _ = (hold, ttl_seconds, claim_proof)
        return True

    async def release(  # ruff: ignore[unused-self] - must match the usage-hold port's instance methods.
        self,
        hold: UsageHoldToken,
    ) -> None:
        """Ignore an inert hold release.

        Parameters
        ----------
        hold : UsageHoldToken
            Inert ownership token.
        """
        _ = hold

    async def release_nowait(  # ruff: ignore[unused-self] - must match the usage-hold port's instance methods.
        self,
        hold: UsageHoldToken,
    ) -> None:
        """Ignore an inert hold release.

        Parameters
        ----------
        hold : UsageHoldToken
            Inert ownership token.
        """
        _ = hold

    async def drain(  # ruff: ignore[unused-self] - must match the usage-hold port's instance methods.
        self,
        *,
        deadline_seconds: float | None = None,
    ) -> None:
        """Return immediately because inert holds never schedule releases.

        Parameters
        ----------
        deadline_seconds : float | None
            Ignored by inert holds.
        """
        _ = deadline_seconds

    async def release_owned(  # ruff: ignore[unused-self] - must match the usage-hold port's instance methods.
        self,
        owner: object,
        *,
        deadline_seconds: float | None = None,
    ) -> None:
        """Ignore an inert owner release.

        Parameters
        ----------
        owner : object
            Ignored by inert holds.
        deadline_seconds : float | None
            Ignored by inert holds.
        """
        _ = (owner, deadline_seconds)

    def is_held(  # ruff: ignore[unused-self] - must match the usage-hold port's instance methods.
        self,
        run_id: uuid.UUID,
    ) -> bool:
        """Report that inert holds never mark a run as held.

        Parameters
        ----------
        run_id : uuid.UUID
            Ignored by inert holds.

        Returns
        -------
        bool
            Always ``False``.
        """
        _ = run_id
        return False

    def owners_of(  # ruff: ignore[unused-self] - must match the usage-hold port's instance methods.
        self,
        run_id: uuid.UUID,
    ) -> frozenset[object]:
        """Report that inert holds have no owners.

        Parameters
        ----------
        run_id : uuid.UUID
            Ignored by inert holds.

        Returns
        -------
        frozenset[object]
            Always empty.
        """
        _ = run_id
        return frozenset()


__all__ = [
    "InertUsageHolds",
    "UsageHoldPort",
    "UsageHoldToken",
    "owner_key",
]

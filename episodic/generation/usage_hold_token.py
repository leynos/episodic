"""Identify one invocation's ownership of a run's usage hold.

A duplicate invocation that finds a run already held joins the existing hold
with its own token, so releasing one invocation's token never releases the
other's ownership. The token is deliberately a tiny value: the holds registry
compares tokens, and the invocation that holds one keeps it across await
points.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import uuid

__all__ = ["UsageHoldToken"]


@dc.dataclass(frozen=True, slots=True)
class UsageHoldToken:
    """Identify one invocation's ownership of a run's usage hold.

    Attributes
    ----------
    run_id : uuid.UUID
        The run the hold covers.
    owner : object
        The invocation that took or reused the hold. Two tokens with the same
        owner and run compare equal; another invocation's token never does.
    is_forced : bool
        Whether this token releases every owner, used only by shutdown.
    """

    run_id: uuid.UUID
    owner: object = dc.field(repr=False)
    is_forced: bool = dc.field(default=False, compare=False, repr=False)

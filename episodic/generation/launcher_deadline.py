"""Bound generation-run execution inside the lease that covers it.

A run holds an execution lease for :attr:`LeaseSettings.lease_seconds`. The
launcher requests cancellation of the work once
:attr:`LeaseSettings.execution_seconds` have elapsed, keeping
``margin_seconds`` between the deadline and lease expiry. An expired lease
therefore implies that no correctly functioning worker still holds the run.

The deadline is absolute for the complete invocation: hold acquisition, the
quality-mode read, and the content-generation graph all share the one
``asyncio.timeout`` scope derived from :class:`LeaseSettings`. The
:class:`~episodic.canonical.execution_deadline.ExecutionDeadline` handed to the
graph is computed from the same window, so a slow pre-graph read shortens the
graph's remaining window rather than starting a fresh one.

Examples
--------
>>> LeaseSettings(lease_seconds=900, margin_seconds=60).execution_seconds
840.0
"""

import asyncio
import dataclasses as dc
import math
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.canonical.execution_deadline import ExecutionDeadline
    from episodic.observability import MonotonicClockPort


@dc.dataclass(frozen=True, slots=True)
class LeaseSettings:
    """Lease length and the margin kept between deadline and expiry.

    Attributes
    ----------
    lease_seconds : float
        Duration written to ``lease_expires_at`` at claim time.
    margin_seconds : float
        Time kept between the execution deadline and lease expiry so that a
        stop request always precedes expiry on the worker's clock.

    Raises
    ------
    ValueError
        If either setting is not finite, the margin is not positive, or the
        margin leaves no positive execution window.
    """

    lease_seconds: float = 900.0
    margin_seconds: float = 60.0

    def __post_init__(self) -> None:
        """Reject settings that leave no positive execution window."""
        if not (
            math.isfinite(self.lease_seconds) and math.isfinite(self.margin_seconds)
        ):
            msg = "lease_seconds and margin_seconds must be finite."
            raise ValueError(msg)
        if self.margin_seconds <= 0:
            msg = "margin_seconds must be positive."
            raise ValueError(msg)
        if self.margin_seconds >= self.lease_seconds:
            msg = "margin_seconds must be less than lease_seconds."
            raise ValueError(msg)

    @property
    def execution_seconds(self) -> float:
        """Time a run may execute, excluding the safety margin.

        Returns
        -------
        float
            ``lease_seconds - margin_seconds``.
        """
        return self.lease_seconds - self.margin_seconds

    @property
    def usage_hold_seconds(self) -> float:
        """Lifetime one usage hold covers before its server-side timeout.

        A correct worker releases the hold once the draft's usage is durable,
        usually well inside the execution window, and a worker still holding
        returned usage only in memory re-arms its hold through a keepalive
        every third of this lifetime: while doing the draft event write, its
        cancellation cleanup, a failure path's preservation or a retained
        retry. A re-arm that is refused offers the draft to the durable spool.

        A hold lapse and loss of returned usage are different: the hold can
        lapse when re-arms fail for a whole lifetime even while a spool save
        succeeds, because a spool save makes the draft's usage durable rather
        than keeping the hold's row lock alive. Losing the usage row lock does
        not lose the usage; the suspended spool row is replayed and costed
        when a reclaiming sweep or an authorized terminal transaction next
        processes the run (an observe-only sweep does not reclaim, and a
        reclaiming sweep skips a locked run). The accepted limit in ADR-0040
        is that a run can become reclaimable while its process is still alive
        once re-arms stop refreshing the hold, and before the spool row is
        durable the draft exists only in memory and the hold's row lock keeps
        the run skipped only while the hold remains effective. The hold is not
        a deadline after which a live worker's usage is abandoned; it bounds
        how long a lapsed hold's row lock can keep a sweep from reclaiming its
        run.

        Returns
        -------
        float
            The lease length plus one safety margin.
        """
        return self.lease_seconds + self.margin_seconds


class GenerationExecutionTimeoutError(RuntimeError):
    """Raised when a run exceeds the execution deadline derived from its lease."""


def execution_deadline(
    settings: LeaseSettings,
    clock: MonotonicClockPort,
) -> ExecutionDeadline:
    """Derive one invocation's absolute execution deadline from its lease."""
    from episodic.canonical.execution_deadline import ExecutionDeadline

    expires_at = clock.monotonic_seconds() + settings.execution_seconds
    return ExecutionDeadline(expires_at=expires_at, clock=clock)


async def run_within_lease[T](
    work: cabc.Awaitable[T],
    settings: LeaseSettings,
    *,
    deadline: ExecutionDeadline | None = None,
) -> T:
    """Await *work* under the execution deadline derived from *settings*.

    When *deadline* is supplied, its remaining time bounds *work* instead of
    a fresh full window, so pre-graph work consumes the same absolute deadline
    the graph receives.

    Parameters
    ----------
    work : collections.abc.Awaitable[T]
        The run's execution work to bound.
    settings : LeaseSettings
        Lease and margin that determine the execution deadline.
    deadline : ExecutionDeadline | None
        Absolute deadline already created for this invocation, if any.

    Returns
    -------
    T
        The value *work* produced when it finished before the deadline.

    Raises
    ------
    GenerationExecutionTimeoutError
        If the enclosing timeout scope expired and the deadline passed.
    TimeoutError
        If *work* raised its own ``TimeoutError`` while the scope had not
        expired; such an inner timeout is not the lease deadline.
    """
    seconds = settings.execution_seconds if deadline is None else deadline.remaining()
    try:
        async with asyncio.timeout(max(0.0, seconds)) as scope:
            return await work
    except TimeoutError as exc:
        if scope.expired():
            msg = "Generation run exceeded its execution deadline."
            raise GenerationExecutionTimeoutError(msg) from exc
        raise

"""The instant by which work done for one generation run must have ended.

A run's execution deadline travels with the work it bounds: the provider
adapter reads it before every attempt, and an evaluator reads it before it
starts. The deadline is a value over a monotonic clock, so it is independent
of wall-clock adjustments.

Examples
--------
>>> from episodic.observability import PerfCounterClock
>>> clock = PerfCounterClock()
>>> deadline = ExecutionDeadline(expires_at=clock.monotonic_seconds() + 60, clock=clock)
>>> deadline.admits(30)
True
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    from episodic.observability import MonotonicClockPort

#: Calendar time reserved beyond an attempt timeout so instrumentation between
#: admission and the HTTP send cannot let the enclosing deadline interrupt an
#: admitted request.
PROVIDER_START_HEADROOM_SECONDS = 1.0


@dc.dataclass(frozen=True, slots=True)
class ExecutionDeadline:
    """The instant by which work done for one run must have ended.

    Attributes
    ----------
    expires_at : float
        A reading of ``clock`` after which no new work may begin.
    clock : MonotonicClockPort
        The monotonic clock the expiry reading came from.
    """

    expires_at: float
    clock: MonotonicClockPort

    def remaining(self) -> float:
        """Return seconds left before the deadline.

        Returns
        -------
        float
            ``expires_at`` minus the current clock reading; non-positive once
            the deadline has passed.
        """
        return self.expires_at - self.clock.monotonic_seconds()

    def admits(self, seconds: float) -> bool:
        """Return whether work expected to take *seconds* still fits.

        Parameters
        ----------
        seconds : float
            Expected duration of the work being considered.

        Returns
        -------
        bool
            ``True`` when the remaining time is at least *seconds*.
        """
        return self.remaining() >= seconds

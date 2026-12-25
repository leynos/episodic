"""Recording metrics and deterministic clocks for adapter observability tests."""

import itertools
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.llm import LLMRequest, LLMResponse


class RecordingMetrics:
    """Capture bounded counters and latency observations."""

    def __init__(self) -> None:
        """Create empty counter and latency stores."""
        self.counters: list[tuple[str, dict[str, str]]] = []
        self.latencies: list[tuple[str, float, dict[str, str]]] = []

    def increment_counter(
        self,
        name: str,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Record one counter increment."""
        self.counters.append((name, dict(labels)))

    def observe_latency_ms(
        self,
        name: str,
        value: float,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Record one latency observation."""
        self.latencies.append((name, value, dict(labels)))


class SteppingClock:
    """Return deterministic half-second monotonic steps."""

    def __init__(self) -> None:
        """Start the timestamp sequence at 1.0 seconds in half-second steps."""
        self._values = itertools.count(start=1.0, step=0.5)

    def monotonic_seconds(self) -> float:
        """Return the next configured timestamp."""
        return next(self._values)


class ManualClock:
    """A monotonic clock that moves only when a test advances it."""

    def __init__(self) -> None:
        """Start with no time elapsed."""
        self._elapsed = 0.0

    def advance(self, seconds: float) -> None:
        """Move the clock forward by ``seconds``."""
        self._elapsed += seconds

    def monotonic_seconds(self) -> float:
        """Return the timestamp, offset so that it never equals a duration."""
        return 1.0 + self._elapsed


class ClockAdvancingLLMPort:
    """LLM fake whose call takes two seconds on a ``ManualClock``.

    Only a timer that spans the provider call observes that time.
    """

    def __init__(self, response: LLMResponse, clock: ManualClock) -> None:
        """Store the canned response and the clock the call advances."""
        self._response = response
        self._clock = clock

    async def generate(self, request: LLMRequest) -> LLMResponse:
        """Advance the clock, then return the canned response."""
        del request
        self._clock.advance(2.0)
        return self._response

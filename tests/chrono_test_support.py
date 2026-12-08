"""Shared fakes and TEI helpers for Chrono tests."""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    from collections import abc as cabc


@dc.dataclass(slots=True)
class FakeChronoMetrics:
    """Capture Chrono metrics for unit assertions."""

    counters: list[tuple[str, dict[str, str]]] = dc.field(default_factory=list)
    latencies: list[tuple[str, float, dict[str, str]]] = dc.field(default_factory=list)

    def increment_counter(
        self,
        name: str,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Capture a counter increment."""
        self.counters.append((name, dict(labels)))

    def observe_latency_ms(
        self,
        name: str,
        value: float,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Capture a latency observation."""
        self.latencies.append((name, value, dict(labels)))


@dc.dataclass(slots=True)
class FakeChronoClock:
    """Provide deterministic monotonic timestamps to Chrono tests."""

    timestamps: list[float]

    def monotonic_seconds(self) -> float:
        """Return the next configured monotonic timestamp."""
        return self.timestamps.pop(0)


def tei_document(body: str) -> str:
    """Wrap a TEI body fixture with the required document header."""
    return (
        "<TEI><teiHeader><fileDesc><title>Chrono test</title></fileDesc>"
        f"</teiHeader><text><body>{body}</body></text></TEI>"
    )

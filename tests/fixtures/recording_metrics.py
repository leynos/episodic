"""Recording metrics sink shared by observability tests."""

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class RecordingMetrics:
    """Record bounded counter increments for assertions."""

    def __init__(self) -> None:
        """Start with no recorded counters."""
        self.counters: list[tuple[str, dict[str, str]]] = []

    def increment_counter(
        self,
        name: str,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Keep one increment with a copied label mapping."""
        self.counters.append((name, dict(labels)))

    def observe_latency_ms(
        self,
        name: str,
        value: float,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Accept latency observations without keeping them."""
        _ = (name, value, labels)

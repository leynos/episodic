"""Warning events and counters for generated artefact validation."""

import typing as typ

from episodic.logging import log_warning

if typ.TYPE_CHECKING:
    from episodic.logging import LoggerHandle
    from episodic.observability import MetricsPort


def _record_rejection(logger: LoggerHandle, metrics: MetricsPort, event: str) -> None:
    """Use the same fixed event name in logs and metrics for one rejection."""
    log_warning(logger, event)
    metrics.increment_counter(event, labels={})

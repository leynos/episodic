"""Warning events and counters for generated artefact validation.

Both ``chapter_marker_generator`` and ``show_notes`` report rejections through this
module, so the log event and the counter for one rejection always share a name.
``episodic.orchestration.prometheus`` exports the counters it recognizes.
"""

import typing as typ

from episodic.logging import log_warning

if typ.TYPE_CHECKING:
    from episodic.logging import LoggerHandle
    from episodic.observability import MetricsPort


def _record_rejection(logger: LoggerHandle, metrics: MetricsPort, event: str) -> None:
    """Use the same fixed event name in logs and metrics for one rejection."""
    log_warning(logger, event)
    metrics.increment_counter(event, labels={})

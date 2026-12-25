"""Observation of one chapter-marker or show-notes generation attempt.

``chapter_marker_generator`` and ``show_notes`` only dispatch, parse and raise.
This module owns the rest: the attempt's span and latency, and the mapping from
each rejection's error type to the event that is logged and counted under one
name. ``episodic.orchestration.prometheus`` exports the counters it recognizes.
"""

import contextlib
import typing as typ

from episodic.generation.chapter_marker_models import (
    ChapterMarkersResponseFormatError,
    _ChapterAlignmentError,
    _InvalidChapterJsonError,
    _InvalidChapterTimingError,
)
from episodic.generation.show_notes_parsing import (
    ShowNotesResponseFormatError,
    _InvalidShowNotesJsonError,
    _InvalidShowNotesTimingError,
)
from episodic.logging import log_warning

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.logging import LoggerHandle
    from episodic.operation_observation import ObservationRuntime

# The public format errors stand for a wrong shape: other causes have subclasses.
_REJECTION_EVENTS: dict[type[Exception], str] = {
    _InvalidChapterJsonError: "chapter_markers_response_invalid_json",
    _InvalidChapterTimingError: "chapter_markers_response_invalid_timing",
    _ChapterAlignmentError: "chapter_markers_alignment_validation_failed",
    ChapterMarkersResponseFormatError: "chapter_markers_response_invalid_structure",
    _InvalidShowNotesJsonError: "show_notes_response_invalid_json",
    _InvalidShowNotesTimingError: "show_notes_response_invalid_timing",
    ShowNotesResponseFormatError: "show_notes_response_invalid_structure",
}


@contextlib.contextmanager
def observe_generation(
    runtime: ObservationRuntime, logger: LoggerHandle, operation: str
) -> cabc.Generator[None]:
    """Time one generation attempt and record its rejection, if any.

    Parameters
    ----------
    runtime : ObservationRuntime
        Metrics sink, clock and tracer that receive the observation.
    logger : LoggerHandle
        Logger of the generator that makes the attempt.
    operation : str
        Fixed operation name, such as ``show_notes.generate``.

    Yields
    ------
    None
        Control, for dispatch, parsing and validation.

    Raises
    ------
    ChapterMarkersResponseFormatError
        Unchanged, after recording why a chapter-marker response was rejected.
    ShowNotesResponseFormatError
        Unchanged, after recording why a show-notes response was rejected.
    """
    with runtime.observe(operation) as observation:
        try:
            yield
        except (ChapterMarkersResponseFormatError, ShowNotesResponseFormatError) as exc:
            event = _REJECTION_EVENTS[type(exc)]
            log_warning(logger, event)
            runtime.metrics.increment_counter(event, labels={})
            observation.failed("invalid_response")
            raise
        observation.succeeded()

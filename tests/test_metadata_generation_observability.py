"""Verify metrics at the chapter-marker and show-notes generator boundaries.

Each case feeds one provider response to a generator from
``episodic.generation.chapter_markers`` or ``episodic.generation.show_notes`` with
recording fakes from ``tests.llm_observability_support``. A rejected response must
increment exactly one counter, named after its cause, and every attempt must
record one latency, covering the provider call, with a bounded outcome and one
closed span.
"""

import dataclasses as dc
import json
import typing as typ

import pytest
from chapter_marker_generation_helpers import FakeLLMPort, valid_llm_response

from episodic.generation.chapter_markers import (
    ChapterMarkersGenerator,
    ChapterMarkersGeneratorConfig,
    ChapterMarkersResponseFormatError,
)
from episodic.generation.show_notes import (
    ShowNotesGenerator,
    ShowNotesGeneratorConfig,
    ShowNotesResponseFormatError,
)
from episodic.llm import LLMTransientProviderError
from episodic.observability import RecordingTracer
from episodic.operation_observation import ObservationRuntime
from tests.llm_observability_support import (
    ClockAdvancingLLMPort,
    ManualClock,
    RecordingMetrics,
)

if typ.TYPE_CHECKING:
    from episodic.llm import LLMError, LLMPort, LLMRequest, LLMResponse

# Well-formed JSON that the decoder still refuses, without a JSONDecodeError.
_OVERSIZED_INTEGER = "9" * 5000
_DEEP_NESTING = "[" * 200_000 + "]" * 200_000

_FORMAT_ERRORS = {
    "chapter_markers": ChapterMarkersResponseFormatError,
    "show_notes": ShowNotesResponseFormatError,
}


@dc.dataclass(frozen=True, slots=True)
class _Attempt:
    """One provider response, and the rejection it should cause, if any."""

    artefact: str
    response: str
    event: str | None = None
    error: str = ""
    segments: dict[str, object] | None = None


_INTRO = '{"chapters": [{"title": "Intro", "start": "PT0S"}]}'
_MALFORMED_JSON = {"json": "{", "integer": _OVERSIZED_INTEGER, "nesting": _DEEP_NESTING}
_ATTEMPTS = {
    "chapters-success": _Attempt("chapter_markers", '{"chapters": []}'),
    "chapters-shape": _Attempt(
        "chapter_markers", "{}", "response_invalid_structure", "chapters"
    ),
    "chapters-duration": _Attempt(
        "chapter_markers",
        '{"chapters": [{"title": "Intro", "start": "yesterday"}]}',
        "response_invalid_timing",
        "start",
    ),
    "chapters-order": _Attempt(
        "chapter_markers",
        '{"chapters": [{"title": "A", "start": "PT0S"}, '
        '{"title": "B", "start": "PT0S"}]}',
        "response_invalid_timing",
        "strictly increasing",
    ),
    "chapters-alignment": _Attempt(
        "chapter_markers",
        _INTRO,
        "alignment_validation_failed",
        "align",
        {"segments": [{"id": "intro", "start": "PT1S"}]},
    ),
    "chapters-locator-conflict": _Attempt(
        "chapter_markers",
        _INTRO,
        "alignment_validation_failed",
        "Conflicting",
        {
            "segments": [
                {"id": "intro", "start": "PT0S"},
                {"id": "intro", "start": "PT1S"},
            ]
        },
    ),
    "chapters-depth": _Attempt(
        "chapter_markers",
        _INTRO,
        "alignment_validation_failed",
        "traversal depth exhausted",
        {"segments": {"nested": json.loads("[" * 24 + "0" + "]" * 24)}},
    ),
    "notes-success": _Attempt("show_notes", '{"entries": []}'),
    "notes-shape": _Attempt(
        "show_notes", "{}", "response_invalid_structure", "entries"
    ),
    "notes-timestamp": _Attempt(
        "show_notes",
        '{"entries": [{"topic": "Intro", "summary": "Opening", "timestamp": "now"}]}',
        "response_invalid_timing",
        "ISO 8601 duration",
    ),
} | {
    f"{artefact}-{name}": _Attempt(artefact, text, "response_invalid_json", "JSON")
    for artefact in ("chapter_markers", "show_notes")
    for name, text in _MALFORMED_JSON.items()
}


def _build_generator(
    artefact: str, llm: LLMPort, runtime: ObservationRuntime
) -> ChapterMarkersGenerator | ShowNotesGenerator:
    """Build the generator for ``artefact`` around the given collaborators."""
    if artefact == "chapter_markers":
        chapter_config = ChapterMarkersGeneratorConfig(model="test-model")
        return ChapterMarkersGenerator(llm=llm, config=chapter_config, runtime=runtime)
    notes_config = ShowNotesGeneratorConfig(model="test-model")
    return ShowNotesGenerator(llm=llm, config=notes_config, runtime=runtime)


async def _generate(
    generator: ChapterMarkersGenerator | ShowNotesGenerator, attempt: _Attempt
) -> None:
    """Run ``attempt``, passing segments to the generator that takes them."""
    if isinstance(generator, ChapterMarkersGenerator):
        await generator.generate("<TEI/>", segment_structure=attempt.segments)
    else:
        await generator.generate("<TEI/>")


@pytest.mark.parametrize("attempt", _ATTEMPTS.values(), ids=_ATTEMPTS.keys())
@pytest.mark.asyncio
async def test_attempt_records_its_outcome(attempt: _Attempt) -> None:
    """Record one latency and span, and count each rejection once by cause."""
    metrics = RecordingMetrics()
    tracer = RecordingTracer()
    clock = ManualClock()
    generator = _build_generator(
        attempt.artefact,
        ClockAdvancingLLMPort(valid_llm_response(attempt.response), clock),
        ObservationRuntime(metrics=metrics, clock=clock, tracer=tracer),
    )

    if attempt.event is None:
        await _generate(generator, attempt)
        counters = []
        labels = {"outcome": "success"}
    else:
        with pytest.raises(_FORMAT_ERRORS[attempt.artefact], match=attempt.error):
            await _generate(generator, attempt)
        counters = [(f"{attempt.artefact}_{attempt.event}", {})]
        labels = {"outcome": "failed", "failure_category": "invalid_response"}

    operation = f"{attempt.artefact}.generate"
    assert metrics.counters == counters, "count a rejection once, with no labels"
    assert metrics.latencies == [(f"{operation}.latency_ms", 2000.0, labels)], (
        "time each attempt from dispatch through validation"
    )
    assert [(span.name, span.is_completed) for span in tracer.spans] == [
        (operation, True)
    ], "open and close one span for each attempt"


class _UnavailableLLMPort:
    """Fail every request with one provider error, after some elapsed time."""

    def __init__(self, error: LLMError, clock: ManualClock) -> None:
        """Keep the error to raise and the clock to advance."""
        self.error = error
        self.clock = clock

    async def generate(self, request: LLMRequest) -> LLMResponse:
        """Advance the clock, then raise the configured error."""
        _ = request
        self.clock.advance(2.0)
        raise self.error


@pytest.mark.parametrize("artefact", ["chapter_markers", "show_notes"])
@pytest.mark.asyncio
async def test_provider_failure_is_not_a_rejection(artefact: str) -> None:
    """A provider error is timed and traced, but never counted as a bad response."""
    metrics = RecordingMetrics()
    tracer = RecordingTracer()
    clock = ManualClock()
    error = LLMTransientProviderError("provider unavailable")
    generator = _build_generator(
        artefact,
        _UnavailableLLMPort(error, clock),
        ObservationRuntime(metrics=metrics, clock=clock, tracer=tracer),
    )

    with pytest.raises(LLMTransientProviderError) as caught:
        await generator.generate("<TEI/>")

    labels = {"outcome": "failed", "failure_category": "unexpected_error"}
    assert caught.value is error, "expected the provider's own error"
    assert not metrics.counters, "expected no rejection counter"
    assert metrics.latencies == [(f"{artefact}.generate.latency_ms", 2000.0, labels)], (
        "expected one latency that names an unexpected error"
    )
    assert [(span.name, span.is_completed) for span in tracer.spans] == [
        (f"{artefact}.generate", True)
    ], "expected one completed span"


@pytest.mark.parametrize("artefact", ["chapter_markers", "show_notes"])
def test_parsing_alone_records_nothing(artefact: str) -> None:
    """Only a generation attempt counts a rejection; parsing just raises."""
    metrics = RecordingMetrics()
    response = valid_llm_response("{")
    generator = _build_generator(
        artefact, FakeLLMPort(response), ObservationRuntime(metrics=metrics)
    )

    with pytest.raises(ValueError, match="not valid JSON"):
        generator._result_from_response(response)

    assert not metrics.counters, "expected parsing to leave the metrics sink unused"

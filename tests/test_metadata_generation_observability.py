"""Verify metrics at the chapter-marker and show-notes generator boundaries.

Each case feeds one provider response to a generator from
``episodic.generation.chapter_markers`` or ``episodic.generation.show_notes`` with
recording fakes from ``tests.llm_observability_support``. A rejected response must
increment exactly one counter, named after its cause, and every attempt must
record one latency, covering the provider call, with a bounded outcome and one
closed span.
"""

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


@pytest.mark.parametrize(
    ("response", "segments", "event", "error"),
    [
        pytest.param('{"chapters": []}', None, None, None, id="success"),
        pytest.param("{", None, "response_invalid_json", "JSON", id="json"),
        pytest.param(
            _OVERSIZED_INTEGER, None, "response_invalid_json", "JSON", id="integer"
        ),
        pytest.param(
            _DEEP_NESTING, None, "response_invalid_json", "JSON", id="nesting"
        ),
        pytest.param("{}", None, "response_invalid_structure", "chapters", id="shape"),
        pytest.param(
            '{"chapters": [{"title": "Intro", "start": "yesterday"}]}',
            None,
            "response_invalid_timing",
            "start",
            id="duration",
        ),
        pytest.param(
            '{"chapters": [{"title": "A", "start": "PT0S"}, '
            '{"title": "B", "start": "PT0S"}]}',
            None,
            "response_invalid_timing",
            "strictly increasing",
            id="order",
        ),
        pytest.param(
            '{"chapters": [{"title": "Intro", "start": "PT0S"}]}',
            {"segments": [{"id": "intro", "start": "PT1S"}]},
            "alignment_validation_failed",
            "align",
            id="alignment",
        ),
        pytest.param(
            '{"chapters": [{"title": "Intro", "start": "PT0S"}]}',
            {
                "segments": [
                    {"id": "intro", "start": "PT0S"},
                    {"id": "intro", "start": "PT1S"},
                ]
            },
            "alignment_validation_failed",
            "Conflicting",
            id="locator-conflict",
        ),
        pytest.param(
            '{"chapters": [{"title": "Intro", "start": "PT0S"}]}',
            {"segments": {"nested": json.loads("[" * 24 + "0" + "]" * 24)}},
            "alignment_validation_failed",
            "traversal depth exhausted",
            id="depth",
        ),
    ],
)
@pytest.mark.asyncio
async def test_chapter_marker_metrics(
    response: str,
    segments: dict[str, object] | None,
    event: str | None,
    error: str | None,
) -> None:
    """Record one latency and count each rejected response once."""
    metrics = RecordingMetrics()
    tracer = RecordingTracer()
    clock = ManualClock()
    generator = ChapterMarkersGenerator(
        llm=ClockAdvancingLLMPort(valid_llm_response(response), clock),
        config=ChapterMarkersGeneratorConfig(model="test-model"),
        runtime=ObservationRuntime(metrics=metrics, clock=clock, tracer=tracer),
    )

    if error is None:
        await generator.generate("<TEI/>", segment_structure=segments)
    else:
        with pytest.raises(ChapterMarkersResponseFormatError, match=error):
            await generator.generate("<TEI/>", segment_structure=segments)

    assert metrics.counters == (
        [] if event is None else [(f"chapter_markers_{event}", {})]
    ), "Count the chapter-marker rejection exactly once with no labels"
    labels = (
        {"outcome": "success"}
        if error is None
        else {
            "outcome": "failed",
            "failure_category": "invalid_response",
        }
    )
    assert metrics.latencies == [
        ("chapter_markers.generate.latency_ms", 2000.0, labels)
    ], "Time each chapter-marker attempt from dispatch through validation"
    assert [(span.name, span.is_completed) for span in tracer.spans] == [
        ("chapter_markers.generate", True)
    ], "Open and close one span for each chapter-marker attempt"


@pytest.mark.parametrize(
    ("response", "event", "error"),
    [
        pytest.param('{"entries": []}', None, None, id="success"),
        pytest.param("{", "response_invalid_json", "JSON", id="json"),
        pytest.param(_OVERSIZED_INTEGER, "response_invalid_json", "JSON", id="integer"),
        pytest.param(_DEEP_NESTING, "response_invalid_json", "JSON", id="nesting"),
        pytest.param("{}", "response_invalid_structure", "entries", id="shape"),
        pytest.param(
            '{"entries": [{"topic": "Intro", "summary": "Opening", '
            '"timestamp": "now"}]}',
            "response_invalid_timing",
            "ISO 8601 duration",
            id="timestamp",
        ),
    ],
)
@pytest.mark.asyncio
async def test_show_notes_metrics(
    response: str, event: str | None, error: str | None
) -> None:
    """Emit the equivalent metrics for show-notes generation."""
    metrics = RecordingMetrics()
    tracer = RecordingTracer()
    clock = ManualClock()
    generator = ShowNotesGenerator(
        llm=ClockAdvancingLLMPort(valid_llm_response(response), clock),
        config=ShowNotesGeneratorConfig(model="test-model"),
        runtime=ObservationRuntime(metrics=metrics, clock=clock, tracer=tracer),
    )

    if error is None:
        await generator.generate("<TEI/>")
    else:
        with pytest.raises(ShowNotesResponseFormatError, match=error):
            await generator.generate("<TEI/>")

    assert metrics.counters == (
        [] if event is None else [(f"show_notes_{event}", {})]
    ), "Count the show-notes rejection exactly once with no labels"
    labels = (
        {"outcome": "success"}
        if error is None
        else {
            "outcome": "failed",
            "failure_category": "invalid_response",
        }
    )
    assert metrics.latencies == [("show_notes.generate.latency_ms", 2000.0, labels)], (
        "Time each show-notes attempt from dispatch through validation"
    )
    assert [(span.name, span.is_completed) for span in tracer.spans] == [
        ("show_notes.generate", True)
    ], "Open and close one span for each show-notes attempt"


def _build_generator(
    artefact: str, llm: LLMPort, runtime: ObservationRuntime
) -> ChapterMarkersGenerator | ShowNotesGenerator:
    """Build the generator for ``artefact`` around the given collaborators."""
    if artefact == "chapter_markers":
        chapter_config = ChapterMarkersGeneratorConfig(model="test-model")
        return ChapterMarkersGenerator(llm=llm, config=chapter_config, runtime=runtime)
    notes_config = ShowNotesGeneratorConfig(model="test-model")
    return ShowNotesGenerator(llm=llm, config=notes_config, runtime=runtime)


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

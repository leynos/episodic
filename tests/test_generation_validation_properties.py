"""Hypothesis properties for generation rejection classification.

Arbitrary and structurally plausible provider responses are fed to the
chapter-marker and show-notes generators. Every attempt must either succeed
without a rejection counter or raise the format error with exactly one counter
that the Prometheus exporter registers, and record one latency that agrees.
"""

import asyncio
import json
import typing as typ

import hypothesis.strategies as st
import pytest
from chapter_marker_generation_helpers import FakeLLMPort, valid_llm_response
from hypothesis import given, settings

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
from episodic.operation_observation import ObservationRuntime
from episodic.orchestration.prometheus import PrometheusOrchestrationMetrics
from tests.llm_observability_support import RecordingMetrics, SteppingClock

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_SCALARS = st.one_of(
    st.none(), st.booleans(), st.integers(), st.floats(), st.text(max_size=8)
)
_TEXT_FIELDS = st.one_of(st.sampled_from(["Intro", "Opening", "", "  "]), _SCALARS)
_DURATIONS = st.one_of(
    st.sampled_from(["PT0S", "PT1S", "PT2M", "PT1H", "later", ""]), _SCALARS
)


def _plausible_json(
    key: str, fields: dict[str, st.SearchStrategy[object]]
) -> st.SearchStrategy[str]:
    """Build JSON that is shaped like a response but may break any one rule."""
    entry = st.one_of(st.fixed_dictionaries({}, optional=fields), _SCALARS)
    entries = st.one_of(st.lists(entry, max_size=3), _SCALARS)
    payload = st.one_of(st.fixed_dictionaries({}, optional={key: entries}), entries)
    return payload.map(json.dumps)


_CHAPTER_RESPONSES = st.one_of(
    st.text(max_size=200),
    _plausible_json(
        "chapters",
        {
            "title": _TEXT_FIELDS,
            "start": _DURATIONS,
            "summary": _TEXT_FIELDS,
            "end": _DURATIONS,
            "duration": _DURATIONS,
            "tei_locator": _TEXT_FIELDS,
        },
    ),
)
_SHOW_NOTES_RESPONSES = st.one_of(
    st.text(max_size=200),
    _plausible_json(
        "entries",
        {
            "topic": _TEXT_FIELDS,
            "summary": _TEXT_FIELDS,
            "timestamp": _DURATIONS,
            "tei_locator": _TEXT_FIELDS,
        },
    ),
)


_FORMAT_ERRORS = {
    "chapter_markers": ChapterMarkersResponseFormatError,
    "show_notes": ShowNotesResponseFormatError,
}


def _is_json(text: str) -> bool:
    """Decide independently of the generators whether ``text`` is JSON."""
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _check_attempt(
    attempt: cabc.Coroutine[object, object, object],
    response: str,
    metrics: RecordingMetrics,
    artefact: str,
) -> None:
    """Run one attempt and check that its error, counter and latency agree."""
    try:
        asyncio.run(attempt)
    except _FORMAT_ERRORS[artefact]:
        was_rejected = True
    else:
        was_rejected = False

    assert len(metrics.counters) == int(was_rejected), (
        "count one rejection for a format error and none for a success"
    )
    for name, labels in metrics.counters:
        assert name.startswith(f"{artefact}_"), "count against the right artefact"
        assert (name == f"{artefact}_response_invalid_json") != _is_json(response), (
            "blame the JSON only when the response is not JSON"
        )
        exporter = PrometheusOrchestrationMetrics()
        exporter.increment_counter(name, labels=labels)
        assert f"episodic_{name}_total 1.0" in exporter.render().splitlines(), (
            f"the exporter should register {name}"
        )
    expected = (
        {"outcome": "failed", "failure_category": "invalid_response"}
        if was_rejected
        else {"outcome": "success"}
    )
    assert [(name, labels) for name, _, labels in metrics.latencies] == [
        (f"{artefact}.generate.latency_ms", expected)
    ], "record exactly one latency whose outcome agrees with the attempt"


@pytest.mark.hypothesis
@given(
    response=_CHAPTER_RESPONSES,
    segments=st.sampled_from([
        None,
        {"segments": [{"id": "intro", "start": "PT0S"}]},
    ]),
)
@settings(max_examples=100, deadline=None)
def test_every_chapter_marker_response_is_classified(
    response: str, segments: dict[str, object] | None
) -> None:
    """Each response succeeds or is rejected under exactly one cause."""
    metrics = RecordingMetrics()
    generator = ChapterMarkersGenerator(
        llm=FakeLLMPort(valid_llm_response(response)),
        config=ChapterMarkersGeneratorConfig(model="test-model"),
        runtime=ObservationRuntime(metrics=metrics, clock=SteppingClock()),
    )

    _check_attempt(
        generator.generate("<TEI/>", segment_structure=segments),
        response,
        metrics,
        "chapter_markers",
    )


@pytest.mark.hypothesis
@given(response=_SHOW_NOTES_RESPONSES)
@settings(max_examples=100, deadline=None)
def test_every_show_notes_response_is_classified(response: str) -> None:
    """Each response succeeds or is rejected under exactly one cause."""
    metrics = RecordingMetrics()
    generator = ShowNotesGenerator(
        llm=FakeLLMPort(valid_llm_response(response)),
        config=ShowNotesGeneratorConfig(model="test-model"),
        runtime=ObservationRuntime(metrics=metrics, clock=SteppingClock()),
    )

    _check_attempt(
        generator.generate("<TEI/>"),
        response,
        metrics,
        "show_notes",
    )

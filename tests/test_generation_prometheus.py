"""Export generation metrics through the bounded Prometheus recorder.

The chapter-marker and show-notes generators run with a fake ``LLMPort`` and the real
``episodic.orchestration.prometheus`` recorder. This proves that the names and
labels the generators emit are ones the exporter has registered; a mismatch would
otherwise be dropped without an error.
"""

import pytest
from chapter_marker_generation_helpers import valid_llm_response

from episodic.generation.chapter_markers import (
    ChapterMarkersGenerator,
    ChapterMarkersGeneratorConfig,
)
from episodic.generation.show_notes import (
    ShowNotesGenerator,
    ShowNotesGeneratorConfig,
)
from episodic.operation_observation import ObservationRuntime
from episodic.orchestration.prometheus import PrometheusOrchestrationMetrics
from tests.llm_observability_support import ClockAdvancingLLMPort, ManualClock


@pytest.mark.parametrize("artefact", ["chapter_markers", "show_notes"])
@pytest.mark.asyncio
async def test_generator_observations_reach_the_scrape(artefact: str) -> None:
    """A success and a rejection update the registered generation series."""
    metrics = PrometheusOrchestrationMetrics()
    payload = '{"chapters": []}' if artefact == "chapter_markers" else '{"entries": []}'

    for response in (payload, "{"):
        clock = ManualClock()
        llm = ClockAdvancingLLMPort(valid_llm_response(response), clock)
        generator = (
            ChapterMarkersGenerator(
                llm=llm,
                config=ChapterMarkersGeneratorConfig(model="test-model"),
                runtime=ObservationRuntime(metrics=metrics, clock=clock),
            )
            if artefact == "chapter_markers"
            else ShowNotesGenerator(
                llm=llm,
                config=ShowNotesGeneratorConfig(model="test-model"),
                runtime=ObservationRuntime(metrics=metrics, clock=clock),
            )
        )
        if response == payload:
            await generator.generate("<TEI/>")
        else:
            with pytest.raises(ValueError, match="not valid JSON"):
                await generator.generate("<TEI/>")

    lines = metrics.render().splitlines()
    duration = f"episodic_{artefact}_generation_duration_seconds"
    for expected in (
        f'{duration}_count{{outcome="success"}} 1',
        f'{duration}_sum{{outcome="success"}} 2.0',
        f'{duration}_count{{outcome="failed",failure_category="invalid_response"}} 1',
        f"episodic_{artefact}_response_invalid_json_total 1.0",
    ):
        assert expected in lines, f"the scrape should contain {expected}"

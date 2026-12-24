"""LLM orchestration for chapter-marker generation.

``ChapterMarkersGenerator`` sends a script to an ``LLMPort``, parses the response with
``chapter_marker_models``, and checks it against any supplied segment structure
with ``chapter_marker_segments``. Each attempt is timed from dispatch through
validation, and each rejection is counted by its cause. Callers import the class
from ``episodic.generation.chapter_markers``.
"""

import dataclasses as dc
import json

from episodic.generation._validation_observation import _record_rejection
from episodic.generation.chapter_marker_common import JsonMapping, logger
from episodic.generation.chapter_marker_models import (
    ChapterMarkersGeneratorConfig,
    ChapterMarkersResponseFormatError,
    ChapterMarkersResult,
    _ChapterAlignmentError,
    _InvalidChapterJsonError,
    _InvalidChapterTimingError,
    _parse_result,
)
from episodic.generation.chapter_marker_segments import (
    _validate_chapters_align_to_segments,
)
from episodic.llm import LLMPort, LLMRequest, LLMResponse
from episodic.logging import log_info
from episodic.operation_observation import ObservationRuntime


def _rejection_event(error: ChapterMarkersResponseFormatError) -> str:
    """Name the log event and counter for one rejected response."""
    match error:
        case _InvalidChapterJsonError():
            return "chapter_markers_response_invalid_json"
        case _InvalidChapterTimingError():
            return "chapter_markers_response_invalid_timing"
        case _ChapterAlignmentError():
            return "chapter_markers_alignment_validation_failed"
        case _:
            return "chapter_markers_response_invalid_structure"


def _require_alignment(
    result: ChapterMarkersResult, segment_structure: JsonMapping | None
) -> None:
    """Raise an alignment error when chapters disagree with the segments."""
    try:
        _validate_chapters_align_to_segments(result, segment_structure)
    except ChapterMarkersResponseFormatError as exc:
        raise _ChapterAlignmentError(str(exc)) from exc


@dc.dataclass(frozen=True, slots=True)
class ChapterMarkersGenerator:
    """Chapter-marker generator service backed by an LLM.

    Parameters
    ----------
    llm : LLMPort
        Provider used to extract chapter markers from a script.
    config : ChapterMarkersGeneratorConfig
        Model, prompt, provider operation and token budget for extraction.
    runtime : ObservationRuntime, optional
        Metrics sink, clock and tracer that record each generation attempt's
        span, latency and validation rejections.
    """

    llm: LLMPort
    config: ChapterMarkersGeneratorConfig
    runtime: ObservationRuntime = dc.field(
        default_factory=ObservationRuntime, kw_only=True
    )

    @staticmethod
    def build_prompt(
        script_tei_xml: str,
        *,
        segment_structure: JsonMapping | None = None,
    ) -> str:
        """Build the user prompt for chapter-marker extraction."""
        prompt_payload: JsonMapping = {"script_tei_xml": script_tei_xml}
        if segment_structure is not None:
            prompt_payload["segment_structure"] = segment_structure
        return json.dumps(prompt_payload, indent=2)

    @staticmethod
    def _result_from_response(response: LLMResponse) -> ChapterMarkersResult:
        """Parse an LLM response into a ChapterMarkersResult."""
        try:
            payload = json.loads(response.text)
        # The decoder raises these for oversized integers and deep nesting too.
        except (ValueError, RecursionError) as exc:
            msg = "LLM response is not valid JSON."
            raise _InvalidChapterJsonError(msg) from exc
        return _parse_result(payload, response)

    async def generate(
        self,
        script_tei_xml: str,
        *,
        segment_structure: JsonMapping | None = None,
    ) -> ChapterMarkersResult:
        """Generate chapter markers from a TEI script body.

        Parameters
        ----------
        script_tei_xml : str
            TEI P5 script from which to extract chapter markers.
        segment_structure : JsonMapping or None, optional
            Explicit segment transitions used to guide extraction and validate
            chapter start times and locators.

        Returns
        -------
        ChapterMarkersResult
            Validated chapter markers and provider usage metadata.

        Raises
        ------
        ChapterMarkersResponseFormatError
            If the response is malformed or its markers fail timing or
            segment-alignment validation.
        """
        prompt = self.build_prompt(
            script_tei_xml,
            segment_structure=segment_structure,
        )
        request = LLMRequest(
            model=self.config.model,
            prompt=prompt,
            system_prompt=self.config.system_prompt,
            provider_operation=self.config.provider_operation,
            token_budget=self.config.token_budget,
        )
        log_info(logger, "chapter_markers_generation_requested")
        with self.runtime.observe("chapter_markers.generate") as observation:
            response = await self.llm.generate(request)
            try:
                result = self._result_from_response(response)
                log_info(
                    logger,
                    "chapter_markers_response_parsed chapter_count=%s",
                    len(result.chapters),
                )
                _require_alignment(result, segment_structure)
            except ChapterMarkersResponseFormatError as exc:
                _record_rejection(logger, self.runtime.metrics, _rejection_event(exc))
                observation.failed("invalid_response")
                raise
            observation.succeeded()
        return result

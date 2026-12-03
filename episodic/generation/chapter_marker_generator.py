"""LLM orchestration for chapter-marker generation."""

import dataclasses as dc
import json
import typing as typ

from episodic.generation._validation_observation import _record_rejection
from episodic.generation.chapter_marker_common import JsonMapping, logger
from episodic.generation.chapter_marker_models import (
    ChapterMarkersGeneratorConfig,
    ChapterMarkersResponseFormatError,
    ChapterMarkersResult,
    _decode_object,
    _InvalidChapterTimingError,
    _parse_chapter,
    _require_list,
)
from episodic.generation.chapter_marker_segments import (
    _validate_chapters_align_to_segments,
)
from episodic.llm import LLMPort, LLMRequest, LLMResponse
from episodic.logging import log_info
from episodic.observability import NoopMetrics, NoopTracer, PerfCounterClock
from episodic.operation_observation import OperationObservation

if typ.TYPE_CHECKING:
    from episodic.observability import MetricsPort, MonotonicClockPort


@dc.dataclass(frozen=True, slots=True)
class ChapterMarkersGenerator:
    """Chapter-marker generator service backed by an LLM.

    Parameters
    ----------
    llm : LLMPort
        Provider used to extract chapter markers from a script.
    config : ChapterMarkersGeneratorConfig
        Model, prompt, provider operation and token budget for extraction.
    metrics : MetricsPort, optional
        Sink for generation latency and validation rejection counts.
    clock : MonotonicClockPort, optional
        Clock used to measure elapsed generation time.
    """

    llm: LLMPort
    config: ChapterMarkersGeneratorConfig
    metrics: MetricsPort = dc.field(default_factory=NoopMetrics, kw_only=True)
    clock: MonotonicClockPort = dc.field(default_factory=PerfCounterClock, kw_only=True)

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

    def _result_from_response(self, response: LLMResponse) -> ChapterMarkersResult:
        """Parse an LLM response into a ChapterMarkersResult."""
        try:
            payload = json.loads(response.text)
        except json.JSONDecodeError as exc:
            msg = "LLM response is not valid JSON."
            _record_rejection(
                logger, self.metrics, "chapter_markers_response_invalid_json"
            )
            raise ChapterMarkersResponseFormatError(msg) from exc

        try:
            payload_dict = _decode_object(payload, "response")
            chapters_raw = _require_list(payload_dict.get("chapters"), "chapters")
            chapters = tuple(
                _parse_chapter(_decode_object(chapter, "chapter"))
                for chapter in chapters_raw
            )
            result = ChapterMarkersResult(
                chapters=chapters,
                usage=response.usage,
                model=response.model,
                provider_response_id=response.provider_response_id,
                finish_reason=response.finish_reason,
            )
        except _InvalidChapterTimingError:
            _record_rejection(
                logger, self.metrics, "chapter_markers_response_invalid_timing"
            )
            raise
        except ChapterMarkersResponseFormatError:
            _record_rejection(
                logger, self.metrics, "chapter_markers_response_invalid_structure"
            )
            raise
        except ValueError as exc:
            _record_rejection(
                logger, self.metrics, "chapter_markers_response_invalid_timing"
            )
            raise ChapterMarkersResponseFormatError(str(exc)) from exc
        log_info(
            logger,
            "chapter_markers_response_parsed chapter_count=%s",
            len(result.chapters),
        )
        return result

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
        with OperationObservation(
            NoopTracer(), self.metrics, self.clock, "chapter_markers.generate"
        ) as observation:
            response = await self.llm.generate(request)
            try:
                result = self._result_from_response(response)
            except ChapterMarkersResponseFormatError:
                observation.failed("invalid_response")
                raise
            try:
                _validate_chapters_align_to_segments(result, segment_structure)
            except ChapterMarkersResponseFormatError:
                _record_rejection(
                    logger, self.metrics, "chapter_markers_alignment_validation_failed"
                )
                observation.failed("invalid_response")
                raise
            observation.succeeded()
        return result

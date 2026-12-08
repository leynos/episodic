"""Unit tests for Chrono's minimal LangGraph seam."""

import asyncio
import dataclasses as dc
import json
import typing as typ

import pytest

from episodic.qa.chrono import (
    ChronoEstimatorMetadata,
    ChronoEvaluationRequest,
    ChronoRuntimeEstimate,
    ChronoRuntimeEstimator,
)
from episodic.qa.chrono_langgraph import (
    ChronoGraphState,
    build_chrono_graph,
)


@dc.dataclass(slots=True)
class _FakeChronoEvaluator:
    """Return one canned Chrono estimate."""

    result: ChronoRuntimeEstimate
    requests: list[ChronoEvaluationRequest] = dc.field(default_factory=list)

    async def evaluate(
        self,
        request: ChronoEvaluationRequest,
    ) -> ChronoRuntimeEstimate:
        """Return the canned result after capturing the request."""
        self.requests.append(request)
        return self.result


@dc.dataclass(slots=True)
class _FailingChronoEvaluator:
    """Raise a canned exception for graph observability tests."""

    error: Exception

    async def evaluate(
        self,
        request: ChronoEvaluationRequest,
    ) -> ChronoRuntimeEstimate:
        """Raise the canned error."""
        raise self.error


def _request() -> ChronoEvaluationRequest:
    """Return a Chrono evaluation request with one spoken line."""
    return ChronoEvaluationRequest(
        script_tei_xml=(
            "<TEI><text><body><sp><p>Hello from Chrono.</p></sp></body></text></TEI>"
        )
    )


def _tei_document(body: str) -> str:
    """Wrap a TEI body fixture with the required document header."""
    return (
        "<TEI><teiHeader><fileDesc><title>Chrono graph test</title></fileDesc>"
        f"</teiHeader><text><body>{body}</body></text></TEI>"
    )


def _result() -> ChronoRuntimeEstimate:
    """Return a canned Chrono estimate of two seconds."""
    return ChronoRuntimeEstimate(
        estimated_seconds=2,
        metadata=ChronoEstimatorMetadata(
            estimator_name="chrono-naive-word-count",
            estimator_version="1",
            input_character_count=75,
            spoken_word_count=3,
            words_per_minute=150,
        ),
    )


def _capture_log_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, tuple[object, ...], dict[str, object]]]:
    """Capture messages emitted through one patched Chrono logging wrapper."""
    calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    def capture(
        logger: object,
        msg: str,
        *args: object,
        **kwargs: object,
    ) -> None:
        """Record the message and its arguments for assertions."""
        del logger
        calls.append((msg, args, kwargs))

    monkeypatch.setattr("episodic.qa.chrono_langgraph.log_error", capture)
    return calls


@pytest.mark.asyncio
async def test_chrono_node_requires_chrono_request() -> None:
    """Graph node should require a chrono_request in graph state."""
    evaluator = _FakeChronoEvaluator(_result())
    graph = build_chrono_graph(evaluator)

    with pytest.raises(KeyError, match="chrono_request"):
        await graph.ainvoke(ChronoGraphState())


@pytest.mark.asyncio
async def test_chrono_node_logs_missing_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Graph node should log context before raising for missing input."""
    evaluator = _FakeChronoEvaluator(_result())
    graph = build_chrono_graph(evaluator)
    errors = _capture_log_calls(monkeypatch)
    with pytest.raises(KeyError, match="chrono_request"):
        await graph.ainvoke(ChronoGraphState())

    assert errors == [
        (
            "%s",
            ('{"event": "chrono_graph_request_missing", "has_chrono_result": false}',),
            {},
        )
    ], "Expected values to match"


@pytest.mark.asyncio
async def test_chrono_node_calls_evaluator_and_stores_result() -> None:
    """The graph node should call the evaluator and return a result delta."""
    request = _request()
    result = _result()
    evaluator = _FakeChronoEvaluator(result)
    graph = build_chrono_graph(evaluator)

    state = await graph.ainvoke(ChronoGraphState(chrono_request=request))

    assert evaluator.requests == [request], "Expected values to match"
    assert state["chrono_result"] == result, "Expected values to match"


@pytest.mark.asyncio
async def test_chrono_graph_propagates_result_and_metadata() -> None:
    """Graph should propagate Chrono's local estimate and metadata."""
    result = _result()
    graph = build_chrono_graph(_FakeChronoEvaluator(result))

    state = await graph.ainvoke(ChronoGraphState(chrono_request=_request()))
    chrono_result = typ.cast("ChronoRuntimeEstimate", state["chrono_result"])

    assert chrono_result.estimated_seconds == 2, "Expected values to match"
    assert chrono_result.metadata.estimator_name == "chrono-naive-word-count", (
        "Expected values to match"
    )
    assert chrono_result.metadata.spoken_word_count == 3, "Expected values to match"
    assert not hasattr(chrono_result, "usage"), "Expected condition to be false"


@pytest.mark.asyncio
async def test_chrono_node_logs_evaluation_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Graph node should log context before propagating evaluator failures."""
    graph = build_chrono_graph(_FailingChronoEvaluator(ValueError("bad TEI")))
    request = _request()
    errors = _capture_log_calls(monkeypatch)
    with pytest.raises(ValueError, match="bad TEI"):
        await graph.ainvoke(ChronoGraphState(chrono_request=request))

    expected_error_event = json.dumps(
        {
            "event": "chrono_graph_evaluation_failed",
            "input_character_count": len(request.script_tei_xml),
            "error_type": "value_error",
        },
        sort_keys=True,
    )
    expected_errors = [
        (
            "%s",
            (expected_error_event,),
            {},
        )
    ]
    assert errors == expected_errors, "Log the failure without evaluator exception text"
    assert "bad TEI" not in repr(errors), (
        "the graph failure log must not include evaluator exception text"
    )


@pytest.mark.asyncio
async def test_chrono_node_bounds_input_derived_error_class_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use a bounded category when an evaluator class name is input-derived."""
    dynamic_error = type("HostSecretDialogueFragmentError", (RuntimeError,), {})
    graph = build_chrono_graph(_FailingChronoEvaluator(dynamic_error("boom")))
    request = _request()
    errors = _capture_log_calls(monkeypatch)
    with pytest.raises(dynamic_error):
        await graph.ainvoke(ChronoGraphState(chrono_request=request))

    expected_error_event = json.dumps(
        {
            "event": "chrono_graph_evaluation_failed",
            "input_character_count": len(request.script_tei_xml),
            "error_type": "runtime_error",
        },
        sort_keys=True,
    )
    assert errors == [
        (
            "%s",
            (expected_error_event,),
            {},
        )
    ], "the graph log must use the bounded error category"
    assert "HostSecretDialogueFragmentError" not in repr(errors), (
        "the input-derived class name must not reach the log"
    )


@pytest.mark.asyncio
async def test_chrono_graph_handles_concurrent_invocations() -> None:
    """A shared graph and evaluator should keep concurrent state isolated."""
    evaluator = ChronoRuntimeEstimator()
    graph = build_chrono_graph(evaluator)
    requests = [
        ChronoEvaluationRequest(
            script_tei_xml=_tei_document(f"<sp><p>{'token ' * (index + 1)}</p></sp>")
        )
        for index in range(5)
    ]
    expected_word_counts = list(range(1, 6))

    states = await asyncio.gather(
        *(
            graph.ainvoke(ChronoGraphState(chrono_request=request))
            for request in requests
        )
    )
    results = [
        typ.cast("ChronoRuntimeEstimate", state["chrono_result"]) for state in states
    ]

    assert [r.metadata.spoken_word_count for r in results] == expected_word_counts, (
        "concurrent graph invocations must preserve per-request spoken word counts"
    )
    assert results == [evaluator.estimate(request) for request in requests], (
        "concurrent graph invocations must match direct estimator results"
    )

"""Tests for ShowNotesToolExecutor.

These tests drive ``ShowNotesToolExecutor`` through ``episodic.orchestration`` with
a fake ``LLMPort``. They cover the execution model it selects, the actions and
model tiers it rejects, the observation runtime it passes to
its generator, and how it translates generator and provider failures.
"""

import json
import typing as typ

import pytest

from episodic.generation import (
    ShowNotesEntry,
    ShowNotesResponseFormatError,
)
from episodic.llm import (
    LLMProviderOperation,
    LLMProviderResponseError,
    LLMTransientProviderError,
)
from episodic.observability import RecordingTracer
from episodic.operation_observation import ObservationRuntime
from episodic.orchestration import (
    ActionKind,
    ModelTier,
    PlannedAction,
    ShowNotesFormatError,
    ShowNotesToolExecutor,
    ToolExecutionError,
    UnsupportedActionError,
)
from episodic.orchestration._types import ShowNotesGeneratorNotInitializedError
from tests._orchestration_fakes import (
    _config,
    _FakeLLMPort,
    _InjectedToolExecutionError,
    _LLMErrorShowNotesGenerator,
    _MalformedShowNotesGenerator,
    _planned_action,
    _RaisingShowNotesGenerator,
    _request,
    _response,
    _usage,
)
from tests.llm_observability_support import RecordingMetrics, SteppingClock

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@pytest.mark.asyncio
async def test_show_notes_tool_executor_uses_execution_model_and_returns_result() -> (
    None
):
    """Show-notes tool execution should honour the configured execution tier."""
    llm = _FakeLLMPort([
        _response(
            json.dumps({
                "entries": [
                    {
                        "topic": "Introduction",
                        "summary": "Opening remarks.",
                        "timestamp": "PT0M30S",
                    }
                ]
            }),
            model="gpt-4o-mini",
            usage=_usage(input_tokens=18, output_tokens=7),
        )
    ])
    metrics = RecordingMetrics()
    tracer = RecordingTracer()
    tool_executor = ShowNotesToolExecutor(
        llm=llm,
        config=_config(),
        runtime=ObservationRuntime(
            metrics=metrics, clock=SteppingClock(), tracer=tracer
        ),
    )

    result = await tool_executor.execute(_planned_action(), _request())

    assert [(name, value) for name, value, _ in metrics.latencies] == [
        ("show_notes.generate.latency_ms", 500.0)
    ], "The executor should pass its sink and clock to its default generator"
    assert [span.name for span in tracer.spans] == ["show_notes.generate"], (
        "The executor should pass its tracer to its default generator"
    )
    assert result.model == "gpt-4o-mini", "Expected values to match"
    assert result.usage == _usage(input_tokens=18, output_tokens=7), (
        "Expected values to match"
    )
    assert result.show_notes_result is not None, "Expected value to be present"
    assert result.show_notes_result.entries[0] == ShowNotesEntry(
        topic="Introduction",
        summary="Opening remarks.",
        timestamp="PT0M30S",
    ), "Expected values to match"

    request = llm.requests[0]
    assert request.model == "gpt-4o-mini", "Expected values to match"
    assert request.provider_operation == LLMProviderOperation.CHAT_COMPLETIONS, (
        "Expected values to match"
    )


def test_show_notes_executor_rejects_a_runtime_it_would_ignore() -> None:
    """A supplied generator keeps its own runtime, so passing both is an error."""
    with pytest.raises(ValueError, match="runtime applies only"):
        ShowNotesToolExecutor(
            llm=_FakeLLMPort([]),
            config=_config(),
            generator=typ.cast("typ.Any", _RaisingShowNotesGenerator()),
            runtime=ObservationRuntime(),
        )


@pytest.mark.asyncio
async def test_show_notes_tool_executor_accepts_execution_tier_string() -> None:
    """Show-notes executor should normalize valid string model tiers."""
    llm = _FakeLLMPort([
        _response(
            json.dumps({
                "entries": [
                    {
                        "topic": "Introduction",
                        "summary": "Opening remarks.",
                    }
                ]
            }),
            model="gpt-4o-mini",
            usage=_usage(input_tokens=18, output_tokens=7),
        )
    ])
    tool_executor = ShowNotesToolExecutor(llm=llm, config=_config())
    action = PlannedAction(
        action_id="action-1",
        action_kind=ActionKind.GENERATE_SHOW_NOTES,
        rationale="Show notes are needed for downstream publication surfaces.",
        model_tier="execution",
        required_inputs=("script_tei_xml",),
    )

    result = await tool_executor.execute(action, _request())

    assert result.model_tier == ModelTier.EXECUTION, "Expected values to match"


def test_show_notes_tool_executor_rejects_unsupported_action_kind() -> None:
    """Unsupported action kinds should fail before tool execution."""
    with pytest.raises(ValueError, match="Unknown action kind: 'generate_guest_bio'"):
        PlannedAction(
            action_id="action-2",
            action_kind=typ.cast("ActionKind", "generate_guest_bio"),
            rationale="Not supported in this slice.",
            model_tier=ModelTier.EXECUTION,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_tier", "expected_tier_pattern"),
    [(ModelTier.PLANNING, r"ModelTier\.EXECUTION")],
)
async def test_show_notes_executor_rejects_planning_tier(
    model_tier: ModelTier,
    expected_tier_pattern: str,
) -> None:
    """Show-notes execution should only run on the execution model tier."""
    llm = _FakeLLMPort([])
    tool_executor = ShowNotesToolExecutor(llm=llm, config=_config())
    planning_tier_action = PlannedAction(
        action_id="action-1",
        action_kind=ActionKind.GENERATE_SHOW_NOTES,
        rationale="Show notes are needed for downstream publication surfaces.",
        model_tier=model_tier,
        required_inputs=("script_tei_xml",),
    )

    with pytest.raises(UnsupportedActionError, match=expected_tier_pattern):
        await tool_executor.execute(planning_tier_action, _request())


@pytest.mark.asyncio
async def test_show_notes_executor_rejects_uninitialized_generator() -> None:
    """A missing generator must fail before show-notes generation starts."""
    llm = _FakeLLMPort([])
    tool_executor = ShowNotesToolExecutor(llm=llm, config=_config())
    object.__setattr__(tool_executor, "generator", None)

    with pytest.raises(
        ShowNotesGeneratorNotInitializedError,
        match=r"^Show-notes generator was not initialized$",
    ):
        await tool_executor.execute(_planned_action(), _request())

    assert not llm.requests, "missing generators must fail before any LLM request"


@pytest.mark.asyncio
async def test_show_notes_tool_executor_wraps_generator_failures() -> None:
    """Show-notes tool should surface deterministic execution failures."""
    tool_executor = ShowNotesToolExecutor(
        llm=typ.cast("typ.Any", None),
        config=_config(),
        generator=typ.cast("typ.Any", _RaisingShowNotesGenerator()),
    )

    with pytest.raises(ToolExecutionError) as exc_info:
        await tool_executor.execute(_planned_action(), _request())

    assert isinstance(exc_info.value, _InjectedToolExecutionError), (
        "Expected value to have the required type"
    )


@pytest.mark.asyncio
async def test_show_notes_executor_wraps_format_error_distinctly() -> None:
    """Structured show-notes validation errors should keep a distinct wrapper."""
    tool_executor = ShowNotesToolExecutor(
        llm=typ.cast("typ.Any", None),
        config=_config(),
        generator=typ.cast("typ.Any", _MalformedShowNotesGenerator()),
    )

    with pytest.raises(
        ShowNotesFormatError, match="malformed structured JSON"
    ) as exc_info:
        await tool_executor.execute(_planned_action(), _request())

    assert isinstance(exc_info.value.__cause__, ShowNotesResponseFormatError), (
        "Expected value to have the required type"
    )


@pytest.mark.asyncio
async def _show_notes_format_error_is_subtype_test() -> None:
    """Structured show-notes validation errors should remain distinguishable."""
    tool_executor = ShowNotesToolExecutor(
        llm=typ.cast("typ.Any", None),
        config=_config(),
        generator=typ.cast("typ.Any", _MalformedShowNotesGenerator()),
    )

    with pytest.raises(ToolExecutionError) as exc_info:
        await tool_executor.execute(_planned_action(), _request())

    assert isinstance(exc_info.value, ShowNotesFormatError), (
        "Expected value to have the required type"
    )
    assert type(exc_info.value) is not ToolExecutionError, "Expected values to differ"


test_show_notes_executor_format_error_is_subtype_of_tool_execution_error = (
    _show_notes_format_error_is_subtype_test
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_factory",
    [
        pytest.param(
            lambda: LLMTransientProviderError("provider transiently failed"),
            id="transient_provider_error",
        ),
        pytest.param(
            lambda: LLMProviderResponseError("provider rejected the response"),
            id="provider_response_error",
        ),
    ],
)
async def test_show_notes_executor_propagates_llm_provider_errors(
    error_factory: cabc.Callable[[], BaseException],
) -> None:
    """Provider errors must surface unchanged so callers can classify them."""
    error = error_factory()
    tool_executor = ShowNotesToolExecutor(
        llm=typ.cast("typ.Any", None),
        config=_config(),
        generator=typ.cast("typ.Any", _LLMErrorShowNotesGenerator(error)),
    )

    with pytest.raises(type(error)) as exc_info:
        await tool_executor.execute(_planned_action(), _request())

    assert exc_info.value is error, "Expected values to match"
    assert not isinstance(exc_info.value, ToolExecutionError), (
        "Provider errors must not be wrapped in ToolExecutionError"
    )

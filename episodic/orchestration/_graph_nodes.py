"""Ports-only graph nodes for structured generation orchestration."""

import dataclasses as dc
import importlib
import typing as typ

from episodic.logging import log_event as _log_event
from episodic.orchestration._graph_state import _require_request_and_planner
from episodic.orchestration._metrics import (
    _NOOP_METRICS,
    _observe_tool,
    _observe_usage,
    _Stage,
)
from episodic.orchestration._usage import build_generation_result

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    import episodic.orchestration._dto as dto
    import episodic.orchestration._graph_protocols as protocols
    from episodic.observability import ValueMetricsPort
    from episodic.orchestration._graph_state import GenerationGraphState
else:
    dto = importlib.import_module("episodic.orchestration._dto")
    protocols = importlib.import_module("episodic.orchestration._graph_protocols")


type ExecuteNodeResult = (
    dict[str, tuple[dto.ActionExecutionResult, ...]]
    | dict[str, dto.SuspendedWorkflowResult]
)


@dc.dataclass(frozen=True, slots=True)
class _ActionExecutionContext:
    """Collaborators and model selection shared by one planned execution."""

    tool_executor: protocols.ToolExecutorPort
    selected_execution_model: str
    metrics: ValueMetricsPort


class ExecuteNodeFn(typ.Protocol):
    """Callable protocol for async execute graph nodes."""

    def __call__(
        self, state: GenerationGraphState
    ) -> cabc.Awaitable[ExecuteNodeResult]:
        """Return the async execute-node update for *state*."""


async def _plan_node(
    state: GenerationGraphState,
    *,
    planner: protocols.PlannerPort,
) -> dict[str, dto.PlannerResult]:
    """Validate state and invoke the planner to produce a PlannerResult."""
    request = state.request
    correlation_id = request.correlation_id if request is not None else None
    _log_event(
        "debug",
        "generation_graph.plan_node.start",
        correlation_id=correlation_id,
    )
    if request is None:
        msg = "missing required state value: request"
        raise ValueError(msg)
    try:
        planner_result = await planner.plan(request)
    except Exception as exc:
        _log_event(
            "error",
            "generation_graph.plan_node.error",
            correlation_id=request.correlation_id,
            error=str(exc),
        )
        raise
    result = {"planner_result": planner_result}
    _log_event(
        "debug",
        "generation_graph.plan_node.finish",
        correlation_id=request.correlation_id,
    )
    return result


async def _execute_single_action(
    action: dto.PlannedAction,
    request: dto.GenerationOrchestrationRequest,
    *,
    execution_context: _ActionExecutionContext,
    monotonic_clock: cabc.Callable[[], float],
) -> dto.ActionExecutionResult:
    """Execute one planned action and emit diagnostic log events."""
    started_at = monotonic_clock()
    action_fields = {
        "correlation_id": request.correlation_id,
        "action_id": action.action_id,
        "action_kind": str(action.action_kind),
        "model_tier": str(action.model_tier),
        "execution_model": execution_context.selected_execution_model,
    }
    try:
        with _observe_tool(execution_context.metrics, action.action_kind):
            action_result = await execution_context.tool_executor.execute(
                action, request
            )
    except Exception as exc:
        _log_event(
            "error",
            "generation_graph.execute_node.action.error",
            **action_fields,
            elapsed_ms=round((monotonic_clock() - started_at) * 1000, 1),
            error=str(exc),
        )
        raise
    _observe_usage(execution_context.metrics, _Stage.EXECUTE, action_result.usage)
    action_fields["execution_model"] = action_result.model
    _log_event(
        "debug",
        "generation_graph.execute_node.action.finish",
        **action_fields,
        elapsed_ms=round((monotonic_clock() - started_at) * 1000, 1),
    )
    return action_result


async def _execute_node(
    state: GenerationGraphState,
    *,
    tool_executor: protocols.ToolExecutorPort,
    monotonic_clock: cabc.Callable[[], float],
    metrics: ValueMetricsPort = _NOOP_METRICS,
) -> dict[str, tuple[dto.ActionExecutionResult, ...]]:
    """Validate state and execute each planned action through the tool executor."""
    request = state.request
    correlation_id = request.correlation_id if request is not None else None
    _log_event(
        "debug",
        "generation_graph.execute_node.start",
        correlation_id=correlation_id,
    )
    request, planner_result = _require_request_and_planner(state)
    execution_context = _ActionExecutionContext(
        tool_executor=tool_executor,
        selected_execution_model=planner_result.plan.selected_execution_model,
        metrics=metrics,
    )

    # Keep tool execution ordered so the graph mirrors application-service semantics.
    action_results = [
        await _execute_single_action(
            action,
            request,
            execution_context=execution_context,
            monotonic_clock=monotonic_clock,
        )
        for action in planner_result.plan.steps
    ]
    result = {"action_results": tuple(action_results)}
    _log_event(
        "debug",
        "generation_graph.execute_node.finish",
        correlation_id=request.correlation_id,
    )
    return result


def _finish_node(
    state: GenerationGraphState,
) -> dict[str, dto.GenerationOrchestrationResult]:
    """Aggregate planner and action results into a GenerationOrchestrationResult."""
    request = state.request
    correlation_id = request.correlation_id if request is not None else None
    _log_event(
        "debug",
        "generation_graph.finish_node.start",
        correlation_id=correlation_id,
    )
    request, planner_result = _require_request_and_planner(state)
    try:
        orchestration_result = build_generation_result(
            planner_result,
            state.action_results,
        )
    except Exception as exc:
        _log_event(
            "error",
            "generation_graph.finish_node.error",
            correlation_id=correlation_id,
            error=str(exc),
        )
        raise
    result = {"orchestration_result": orchestration_result}
    _log_event(
        "debug",
        "generation_graph.finish_node.finish",
        correlation_id=correlation_id,
    )
    return result

"""Scrape structured orchestration metrics through the ASGI boundary.

These tests run structured orchestration with the recorder from
``episodic.orchestration.prometheus`` and read the result from the scrape app in
``prometheus_asgi``. They cover completed, failed and resumed runs, zero-valued
series before the first run, and observations that the recorder must ignore.
"""

import math
import typing as typ

import pytest
from falcon import testing

from episodic.orchestration import (
    InMemoryCheckpointStore,
    ResumeWorkflowCommand,
    StageMetrics,
    StructuredPlanningOrchestrator,
    ToolExecutionError,
)
from episodic.orchestration.langgraph import (
    GenerationGraphExtensions,
    GenerationGraphState,
    build_generation_orchestration_graph,
    resume_generation_orchestration,
)
from episodic.orchestration.prometheus import PrometheusOrchestrationMetrics
from episodic.orchestration.prometheus_asgi import create_scrape_app
from tests.fixtures.langgraph_orchestration_support import (
    FakePlanner,
    FakeResumePort,
    FakeToolExecutor,
    build_action_result,
    build_planner_result,
    build_request,
)

if typ.TYPE_CHECKING:
    from episodic.orchestration import (
        ActionExecutionResult,
        GenerationOrchestrationRequest,
        PlannedAction,
        PlannerResult,
    )
    from episodic.orchestration._protocols import ToolExecutorPort

_TOKENS = "episodic_orchestration_tokens_total"


class _FailingExecutor:
    """Fail a tool call with a detail that must stay out of metric labels."""

    async def execute(
        self, action: PlannedAction, context: GenerationOrchestrationRequest
    ) -> ActionExecutionResult:
        """Raise a tool error containing the caller's correlation identifier."""
        del action
        raise ToolExecutionError(context.correlation_id)


class _FailingPlanner:
    """Fail the plan stage with the caller's correlation identifier."""

    async def plan(self, request: GenerationOrchestrationRequest) -> PlannerResult:
        """Raise an error so the plan stage records a failure."""
        raise RuntimeError(request.correlation_id)


class _SteppingClock:
    """Return monotonically increasing readings with a fixed step."""

    def __init__(self, step_seconds: float) -> None:
        """Initialise the clock with the step applied per reading."""
        self._now = 0.0
        self._step_seconds = step_seconds

    def monotonic_seconds(self) -> float:
        """Advance the clock by one step and return the reading."""
        self._now += self._step_seconds
        return self._now


async def _scrape(metrics: PrometheusOrchestrationMetrics) -> testing.Result:
    """Request the recorder's scrape endpoint through Falcon."""
    async with testing.ASGIConductor(create_scrape_app(metrics)) as client:
        result = await client.simulate_get("/metrics")
    assert result.status_code == 200, "the metrics endpoint should respond to scrapes"
    return result


def _samples(scrape: testing.Result) -> dict[str, float]:
    """Read the numeric samples from the tested text exposition."""
    return {
        sample: float(value)
        for sample, value in (
            line.rsplit(" ", 1)
            for line in scrape.text.splitlines()
            if not line.startswith("#")
        )
    }


@pytest.mark.asyncio
async def test_metrics_are_registered_with_bounded_labels_before_a_run() -> None:
    """Fresh recorders expose every series and reject unregistered labels."""
    metrics = PrometheusOrchestrationMetrics()
    metrics.increment_counter(
        "orchestration.stage.failures", labels={"stage": "corr-graph"}
    )
    metrics.increment_counter(
        "orchestration.stage.failures",
        labels={"stage": "plan", "correlation_id": "corr-graph"},
    )
    scrape = await _scrape(metrics)
    samples = _samples(scrape)

    content_type = scrape.headers["content-type"]
    assert content_type == "text/plain; version=0.0.4; charset=utf-8", (
        "the target should advertise the Prometheus text format"
    )
    assert scrape.text.count("# TYPE ") == 13, "every family should be registered"
    assert len(samples) == 44, "unregistered labels must not create new series"
    assert set(samples.values()) == {0.0}, "registered series should start at zero"
    assert "corr-graph" not in scrape.text, "identifiers must stay out of the scrape"


@pytest.mark.asyncio
@pytest.mark.parametrize("use_graph", [False, True], ids=["service", "graph"])
async def test_scrape_counts_completed_and_failed_structured_runs(
    *,
    use_graph: bool,
) -> None:
    """Both planning entry points report the same stages, tokens, and outcomes."""
    metrics = PrometheusOrchestrationMetrics()
    clock = _SteppingClock(step_seconds=0.25)
    planner = FakePlanner(build_planner_result())
    request = build_request()

    async def run(executor: ToolExecutorPort) -> None:
        """Invoke the selected production entry point."""
        if use_graph:
            graph = build_generation_orchestration_graph(
                planner=planner,
                tool_executor=executor,
                extensions=GenerationGraphExtensions(
                    orchestration_metrics=metrics, stage_clock=clock
                ),
            )
            await graph.ainvoke(GenerationGraphState(request=request))
        else:
            await StructuredPlanningOrchestrator(
                planner, executor, metrics=metrics, clock=clock
            ).orchestrate(request)

    await run(FakeToolExecutor(build_action_result()))
    with pytest.raises(RuntimeError, match=request.correlation_id):
        await run(_FailingExecutor())

    samples = _samples(await _scrape(metrics))
    duration = "episodic_orchestration_stage_duration_seconds"
    # The execute stage shares its clock with action timing, so each action
    # contributes two extra readings to the measured stage duration.
    for stage, count, elapsed in (
        ("plan", 2, 0.5),
        ("execute", 2, 1.5),
        ("finish", 1, 0.25),
    ):
        assert samples[f'{duration}_count{{stage="{stage}"}}'] == count, stage
        assert samples[f'{duration}_sum{{stage="{stage}"}}'] == pytest.approx(
            elapsed
        ), stage
    for stage, direction, value in (
        ("plan", "input", 30),
        ("plan", "output", 18),
        ("execute", "input", 10),
        ("execute", "output", 4),
    ):
        series = f'{_TOKENS}{{stage="{stage}",direction="{direction}"}}'
        assert samples[series] == value, series
    failure_series = 'episodic_orchestration_stage_failures_total{stage="execute"}'
    assert samples[failure_series] == 1, (
        "the executor exception should count as one execute-stage failure"
    )
    for outcome in ("success", "failure"):
        series = (
            'episodic_orchestration_tool_executions_total{action_kind="generate_show_notes",'
            f'outcome="{outcome}"}}'
        )
        assert samples[series] == 1, series


@pytest.mark.asyncio
async def test_resume_scrape_counts_new_usage_once() -> None:
    """Resume adds external action usage without recounting the restored plan."""
    metrics = PrometheusOrchestrationMetrics()
    clock = _SteppingClock(step_seconds=0.25)
    checkpoints = InMemoryCheckpointStore()
    action_result = build_action_result()
    graph = build_generation_orchestration_graph(
        planner=FakePlanner(build_planner_result()),
        tool_executor=FakeToolExecutor(action_result),
        extensions=GenerationGraphExtensions(
            checkpoint_port=checkpoints,
            orchestration_metrics=metrics,
            stage_clock=clock,
        ),
    )
    state = await graph.ainvoke(GenerationGraphState(request=build_request()))
    await resume_generation_orchestration(
        checkpoint_port=checkpoints,
        resume_port=FakeResumePort(),
        command=ResumeWorkflowCommand(
            checkpoint_id=state["suspended_result"].checkpoint_id, result=action_result
        ),
        stage_metrics=StageMetrics(metrics, clock),
    )
    samples = _samples(await _scrape(metrics))
    duration = "episodic_orchestration_stage_duration_seconds"
    for stage, count, elapsed in (
        ("suspend", 1, 0.25),
        ("resume", 1, 0.25),
        ("execute", 0, 0.0),
    ):
        assert samples[f'{duration}_count{{stage="{stage}"}}'] == count, stage
        assert samples[f'{duration}_sum{{stage="{stage}"}}'] == pytest.approx(
            elapsed
        ), stage
    assert samples[f'{_TOKENS}{{stage="plan",direction="input"}}'] == 15, (
        "the restored planner result should add no tokens"
    )
    assert samples[f'{_TOKENS}{{stage="resume",direction="input"}}'] == 10, (
        "resume should report the external action's tokens"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("use_graph", [False, True], ids=["service", "graph"])
async def test_plan_stage_failure_is_counted(*, use_graph: bool) -> None:
    """A planner exception counts one plan-stage failure on both entry points."""
    metrics = PrometheusOrchestrationMetrics()
    clock = _SteppingClock(step_seconds=0.25)
    planner = _FailingPlanner()
    request = build_request()
    executor = FakeToolExecutor(build_action_result())

    async def run() -> None:
        """Invoke the selected production entry point."""
        if use_graph:
            graph = build_generation_orchestration_graph(
                planner=planner,
                tool_executor=executor,
                extensions=GenerationGraphExtensions(
                    orchestration_metrics=metrics, stage_clock=clock
                ),
            )
            await graph.ainvoke(GenerationGraphState(request=request))
        else:
            await StructuredPlanningOrchestrator(
                planner, executor, metrics=metrics, clock=clock
            ).orchestrate(request)

    with pytest.raises(RuntimeError, match=request.correlation_id):
        await run()

    samples = _samples(await _scrape(metrics))
    failures = 'episodic_orchestration_stage_failures_total{stage="plan"}'
    duration = "episodic_orchestration_stage_duration_seconds"
    assert samples[failures] == 1, (
        "a planner exception should count as one plan-stage failure"
    )
    assert samples[f'{duration}_count{{stage="plan"}}'] == 1, (
        "the failed plan attempt should still be measured once"
    )
    assert samples[f'{duration}_sum{{stage="plan"}}'] == pytest.approx(0.25), (
        "the plan failure should record the fixed clock duration"
    )


@pytest.mark.asyncio
async def test_resume_unknown_checkpoint_counts_a_failure() -> None:
    """An unknown checkpoint counts one resume-stage failure before raising."""
    metrics = PrometheusOrchestrationMetrics()
    clock = _SteppingClock(step_seconds=0.25)
    with pytest.raises(ValueError, match="unknown checkpoint: missing"):
        await resume_generation_orchestration(
            checkpoint_port=InMemoryCheckpointStore(),
            resume_port=FakeResumePort(),
            command=ResumeWorkflowCommand(
                checkpoint_id="missing", result=build_action_result()
            ),
            stage_metrics=StageMetrics(metrics, clock),
        )
    samples = _samples(await _scrape(metrics))
    failures = 'episodic_orchestration_stage_failures_total{stage="resume"}'
    duration = "episodic_orchestration_stage_duration_seconds"
    assert samples[failures] == 1, (
        "an unknown checkpoint should count as one resume-stage failure"
    )
    assert samples[f'{duration}_count{{stage="resume"}}'] == 1, (
        "the failed resume attempt should still be measured once"
    )
    assert samples[f'{duration}_sum{{stage="resume"}}'] == pytest.approx(0.25), (
        "the resume failure should record the fixed clock duration"
    )


@pytest.mark.asyncio
async def test_invalid_observations_leave_series_unchanged() -> None:
    """Non-finite values and unregistered labels must not alter any series."""
    metrics = PrometheusOrchestrationMetrics()
    before = await _scrape(metrics)
    usage_labels = {"stage": "plan", "direction": "input"}
    latency_labels = {"stage": "plan"}
    for value in (math.nan, math.inf, -math.inf, -1.0):
        metrics.observe_value("orchestration.tokens", value, labels=usage_labels)
        metrics.observe_latency_ms(
            "orchestration.stage.latency_ms", value, labels=latency_labels
        )
    metrics.observe_value("orchestration.tokens", 1.0, labels={"stage": "plan"})
    metrics.observe_value(
        "orchestration.tokens",
        1.0,
        labels={"stage": "plan", "direction": "input", "extra": "value"},
    )
    after = await _scrape(metrics)
    assert after.text == before.text, "rejected observations must not change the scrape"

"""Scrape structured orchestration metrics through the ASGI boundary."""

import typing as typ

import pytest
from falcon import testing

from episodic.orchestration import (
    InMemoryCheckpointStore,
    ResumeWorkflowCommand,
    StructuredPlanningOrchestrator,
)
from episodic.orchestration.langgraph import (
    GenerationGraphExtensions,
    GenerationGraphState,
    build_generation_orchestration_graph,
    resume_generation_orchestration,
)
from episodic.orchestration.prometheus import PrometheusOrchestrationMetrics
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
    )
    from episodic.orchestration._protocols import ToolExecutorPort

_TOKENS = "episodic_orchestration_tokens_total"


class _FailingExecutor:
    """Fail a tool call with a detail that must stay out of metric labels."""

    async def execute(
        self, action: PlannedAction, context: GenerationOrchestrationRequest
    ) -> ActionExecutionResult:
        """Raise an error containing the caller's correlation identifier."""
        del action
        raise RuntimeError(context.correlation_id)


async def _scrape(metrics: PrometheusOrchestrationMetrics) -> testing.Result:
    """Request the recorder's scrape endpoint through Falcon."""
    async with testing.ASGIConductor(metrics.create_scrape_app()) as client:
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
    assert scrape.text.count("# TYPE ") == 4, "all four families should be registered"
    assert len(samples) == 25, "unregistered labels must not create new series"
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
    planner = FakePlanner(build_planner_result())
    request = build_request()

    async def run(executor: ToolExecutorPort) -> None:
        """Invoke the selected production entry point."""
        if use_graph:
            graph = build_generation_orchestration_graph(
                planner=planner,
                tool_executor=executor,
                extensions=GenerationGraphExtensions(orchestration_metrics=metrics),
            )
            await graph.ainvoke(GenerationGraphState(request=request))
        else:
            await StructuredPlanningOrchestrator(
                planner, executor, metrics=metrics
            ).orchestrate(request)

    await run(FakeToolExecutor(build_action_result()))
    with pytest.raises(RuntimeError, match=request.correlation_id):
        await run(_FailingExecutor())

    samples = _samples(await _scrape(metrics))
    for stage, count in {"plan": 2, "execute": 2, "finish": 1}.items():
        duration = "episodic_orchestration_stage_duration_seconds"
        assert samples[f'{duration}_count{{stage="{stage}"}}'] == count, stage
        assert samples[f'{duration}_sum{{stage="{stage}"}}'] > 0, stage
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
    checkpoints = InMemoryCheckpointStore()
    action_result = build_action_result()
    graph = build_generation_orchestration_graph(
        planner=FakePlanner(build_planner_result()),
        tool_executor=FakeToolExecutor(action_result),
        extensions=GenerationGraphExtensions(
            checkpoint_port=checkpoints, orchestration_metrics=metrics
        ),
    )
    state = await graph.ainvoke(GenerationGraphState(request=build_request()))
    await resume_generation_orchestration(
        checkpoint_port=checkpoints,
        resume_port=FakeResumePort(),
        command=ResumeWorkflowCommand(
            checkpoint_id=state["suspended_result"].checkpoint_id, result=action_result
        ),
        metrics=metrics,
    )
    samples = _samples(await _scrape(metrics))
    for stage, count in {"suspend": 1, "resume": 1, "execute": 0}.items():
        assert (
            samples[
                f'episodic_orchestration_stage_duration_seconds_count{{stage="{stage}"}}'
            ]
            == count
        ), stage
    assert samples[f'{_TOKENS}{{stage="plan",direction="input"}}'] == 15, (
        "the restored planner result should add no tokens"
    )
    assert samples[f'{_TOKENS}{{stage="resume",direction="input"}}'] == 10, (
        "resume should report the external action's tokens"
    )

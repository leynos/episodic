"""Composition-root agreement between the API and the launcher graph (D7).

The capability set the REST adapter advertises must be the one the launcher's
graph reports. Both are derived from one graph instance in the composition
root, and this test pins that they are the same object's answer.
"""

import asyncio
import pathlib
import typing as typ
import uuid

import pytest

import episodic.api.runtime as runtime_module
from episodic.api.dependencies import ReadinessProbe
from episodic.canonical.generation_graph_ports import (
    ContentGenerationRequest,
    QualityEvaluation,
    QualityEvaluatorSet,
)
from episodic.canonical.generation_quality import QualityMode
from episodic.canonical.generation_routing import GenerationTerminal, QualityVerdict
from episodic.generation import GenerationSourceLimits
from episodic.observability import NoopValueMetrics, PerfCounterClock
from episodic.orchestration import LangGraphContentGenerationGraph
from tests._content_graph_fakes import RecordingSteps
from tests.generation_run_launcher_observation_support import RecordingMetrics

if typ.TYPE_CHECKING:
    from episodic.api.dependencies import ApiDependencies
    from episodic.llm import LLMRequest, LLMResponse
    from episodic.observability import TracerPort, ValueMetricsPort


class _UnusedLLMPort:
    """LLM port stub that is never invoked by launcher construction."""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """Fail if the composition root calls the unused port."""
        _ = request
        msg = "the unused LLM port must not be called"
        raise AssertionError(msg)

    async def aclose(self) -> None:
        """Accept shutdown without doing anything."""


async def _healthy() -> bool:
    """Return a healthy readiness result without blocking."""
    await asyncio.sleep(0)
    return True


def _unused_uow_factory() -> object:
    """Return a placeholder unit of work."""
    return object()


def _fake_database_probe(
    *args: object, **kwargs: object
) -> tuple[object, object, object, object]:
    """Return a probe, unit-of-work factory, session factory, and hook."""
    _ = (args, kwargs)
    probe = ReadinessProbe(name="database", check=_healthy)
    return probe, _unused_uow_factory, object, _healthy


def _unused_object_store(*args: object, **kwargs: object) -> object:
    """Return a placeholder where the composition root expects an object store."""
    _ = (args, kwargs)
    return object()


def _unused_metrics(*args: object, **kwargs: object) -> ValueMetricsPort:
    """Return a placeholder metrics sink."""
    _ = (args, kwargs)
    return typ.cast("ValueMetricsPort", object())


def _unused_tracer(*args: object, **kwargs: object) -> TracerPort:
    """Return a placeholder tracer."""
    _ = (args, kwargs)
    return typ.cast("TracerPort", object())


def _config(tmp_path: pathlib.Path) -> object:
    """Build the runtime configuration the launcher needs."""
    return runtime_module.RuntimeConfig(
        database_url="postgresql+psycopg://unused",
        source_intake_object_store_root=tmp_path,
        llm_base_url="https://example.test/v1",
        llm_api_key="test-key",
        draft_model="draft-model",
        pricing_snapshot_directory=pathlib.Path("config/pricing-snapshots"),
        authorization_bearer_token="test-token",  # ruff: ignore[hardcoded-password-argument] - local-only test token.
        authorization_principal_id="runtime-test-principal",
        generation_source_limits=GenerationSourceLimits(),
    )


def test_launcher_uses_the_injected_graph(
    tmp_path: pathlib.Path,
) -> None:
    """The launcher stores the exact graph the composition root built."""
    graph = LangGraphContentGenerationGraph(
        QualityEvaluatorSet(()),
        metrics=NoopValueMetrics(),
        monotonic_clock=PerfCounterClock(),
    )
    from episodic.cost.pricing_catalogue import FilePricingCatalogue

    launcher = runtime_module._build_generation_launcher(
        lambda: typ.cast("typ.Any", object()),
        typ.cast("typ.Any", _UnusedLLMPort()),
        runtime_module._GenerationLauncherRuntime(
            metrics=_unused_metrics(),
            tracer=_unused_tracer(),
            content_graph=graph,
            pricing_catalogue=FilePricingCatalogue(
                pathlib.Path("config/pricing-snapshots")
            ),
        ),
        config=typ.cast("typ.Any", _config(tmp_path)),
    )

    assert launcher.content_graph is graph, "the launcher must use the injected graph"


def test_composition_root_advertises_the_graph_capability(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The advertised accepted modes equal the launcher graph's own answer."""
    captured: dict[str, ApiDependencies] = {}

    def _capture(dependencies: ApiDependencies) -> object:
        """Record the dependencies the composition root built."""
        captured["dependencies"] = dependencies
        return object()

    monkeypatch.setattr(
        runtime_module, "_load_runtime_config", lambda: _config(tmp_path)
    )
    monkeypatch.setattr(
        runtime_module,
        "_build_database_probe",
        _fake_database_probe,
    )
    monkeypatch.setattr(runtime_module, "create_app", _capture)
    monkeypatch.setattr(
        runtime_module,
        "_build_llm_port",
        lambda *args, **kwargs: _UnusedLLMPort(),
    )
    monkeypatch.setattr(runtime_module, "FilesystemObjectStore", _unused_object_store)
    monkeypatch.setattr(
        runtime_module,
        "configure_structured_observability",
        lambda level, **_kwargs: (_unused_metrics(), _unused_tracer()),
    )

    runtime_module.create_app_from_env()

    dependencies = captured["dependencies"]
    assert dependencies.accepted_quality_modes == frozenset({
        QualityMode.DRAFT_WITHOUT_QA
    }), dependencies.accepted_quality_modes
    launcher = typ.cast("typ.Any", dependencies.launcher)
    assert (
        launcher.content_graph.accepted_quality_modes()
        == dependencies.accepted_quality_modes
    ), "the API capability set must equal the launcher graph's answer"


class _PassingEvaluator:
    """Evaluator that returns a passing verdict."""

    @property
    def name(self) -> str:
        """The evaluator's stable slug."""
        return "composition-passing"

    async def evaluate(self, subject: object) -> QualityEvaluation:
        """Return a passing verdict."""
        _ = subject
        return QualityEvaluation(self.name, QualityVerdict.PASSED)


def _capture_dependencies(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    metrics: ValueMetricsPort,
) -> ApiDependencies:
    """Run the composition root and return the dependencies it built."""
    captured: dict[str, ApiDependencies] = {}

    def _capture(dependencies: ApiDependencies) -> object:
        """Record the dependencies the composition root built."""
        captured["dependencies"] = dependencies
        return object()

    monkeypatch.setattr(
        runtime_module, "_load_runtime_config", lambda: _config(tmp_path)
    )
    monkeypatch.setattr(runtime_module, "_build_database_probe", _fake_database_probe)
    monkeypatch.setattr(runtime_module, "create_app", _capture)
    monkeypatch.setattr(
        runtime_module,
        "_build_llm_port",
        lambda *args, **kwargs: _UnusedLLMPort(),
    )
    monkeypatch.setattr(runtime_module, "FilesystemObjectStore", _unused_object_store)
    monkeypatch.setattr(
        runtime_module,
        "configure_structured_observability",
        lambda level, **_kwargs: (metrics, _unused_tracer()),
    )

    runtime_module.create_app_from_env()
    return captured["dependencies"]


def test_composition_root_gives_the_graph_the_configured_metrics_sink(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The graph observes through the runtime's sink, not a silent no-op."""
    metrics = RecordingMetrics()

    dependencies = _capture_dependencies(tmp_path, monkeypatch, metrics)

    launcher = typ.cast("typ.Any", dependencies.launcher)
    graph = launcher.content_graph
    assert graph.metrics is metrics, "the composition root must pass its sink"
    assert graph.monotonic_clock is dependencies.monotonic_clock, (
        "the graph and the API must share one clock source"
    )


@pytest.mark.asyncio
async def test_a_configured_graph_reports_evaluation_latency_to_its_sink() -> None:
    """One QA-gated evaluation reaches the sink the root would have supplied."""
    metrics = RecordingMetrics()
    graph = LangGraphContentGenerationGraph(
        QualityEvaluatorSet(
            (_PassingEvaluator(),),
            evaluator_timeout_seconds=1.0,
        ),
        metrics=metrics,
        monotonic_clock=PerfCounterClock(),
    )

    terminal = await graph.run(
        ContentGenerationRequest(
            run_id=uuid.UUID("018fdcf0-0000-7000-8000-000000000042"),
            quality_mode=QualityMode.QA_GATED,
        ),
        steps=RecordingSteps(),
    )

    assert terminal is GenerationTerminal.QA_PASSED_DRAFT_PERSISTED, terminal
    latency = [
        observation
        for observation in metrics.observations
        if observation.kind == "latency_ms"
        and observation.name == "generation_run_qa_evaluation_latency_ms"
    ]
    assert len(latency) == 1, metrics.observations
    assert latency[0].labels["evaluator"] == "composition-passing", latency
    assert latency[0].labels["verdict"] == QualityVerdict.PASSED.value, latency

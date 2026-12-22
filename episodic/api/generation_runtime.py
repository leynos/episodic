"""Compose the generation-run launcher for the Granian runtime.

``_build_generation_launcher`` is called by the ``episodic.api.runtime``
composition root. It assembles the no-QA ``InProcessGenerationRunLauncher``
with an LLM draft generator and a per-unit-of-work ``CostRecorder`` backed by
the shared pricing catalogue, engine, ledger, and snapshot store.
"""

import dataclasses as dc
import typing as typ

from episodic.cost.engine import PricingEngine
from episodic.cost.recorder import CostRecorder
from episodic.generation import (
    InProcessGenerationRunLauncher,
    LLMDraftScriptGenerator,
    LLMDraftScriptGeneratorConfig,
)
from episodic.llm import LLMProviderOperation, LLMTokenBudget

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.canonical.generation_graph_ports import (
        ContentGenerationGraphPort,
    )
    from episodic.canonical.object_store import ObjectStorePort
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.cost.ports import PricingCataloguePort
    from episodic.llm import LLMPort
    from episodic.observability import TracerPort, ValueMetricsPort

    from .runtime_config import RuntimeConfig
    from .types import UowFactory

_DEFAULT_LLM_PROVIDER_NAME = "openai"
_DRAFT_MAX_INPUT_TOKENS = 32_768


@dc.dataclass(frozen=True, slots=True)
class _GenerationLauncherRuntime:
    """Composition inputs for the in-process generation launcher."""

    metrics: ValueMetricsPort
    tracer: TracerPort
    content_graph: ContentGenerationGraphPort
    pricing_catalogue: PricingCataloguePort
    object_store: ObjectStorePort | None = None
    on_run_task_done: cabc.Callable[[uuid.UUID], None] | None = None


def _build_generation_launcher(
    uow_factory: UowFactory,
    llm_port: LLMPort,
    runtime: _GenerationLauncherRuntime,
    *,
    config: RuntimeConfig,
) -> InProcessGenerationRunLauncher:
    """Build the no-QA generation-run launcher from configured runtime inputs."""

    def _cost_recorder(uow: CanonicalUnitOfWork) -> CostRecorder:
        """Build a cost recorder over the unit of work's cost stores."""
        return CostRecorder(
            ledger=uow.cost_ledger,
            snapshots=uow.pricing_snapshots,
            pricing_catalogue=runtime.pricing_catalogue,
            pricing_engine=PricingEngine(),
        )

    return InProcessGenerationRunLauncher(
        uow_factory=uow_factory,
        content_graph=runtime.content_graph,
        draft_generator=LLMDraftScriptGenerator(
            llm=llm_port,
            config=LLMDraftScriptGeneratorConfig(
                model=config.draft_model,
                provider_operation=LLMProviderOperation.CHAT_COMPLETIONS,
                token_budget=LLMTokenBudget(
                    max_input_tokens=_DRAFT_MAX_INPUT_TOKENS,
                    max_output_tokens=config.generation_max_output_tokens,
                    max_total_tokens=(
                        _DRAFT_MAX_INPUT_TOKENS + config.generation_max_output_tokens
                    ),
                ),
                max_response_bytes=config.generation_max_response_bytes,
            ),
        ),
        object_store=runtime.object_store,
        cost_recorder_factory=_cost_recorder,
        provider_name=_DEFAULT_LLM_PROVIDER_NAME,
        provider_operation=LLMProviderOperation.CHAT_COMPLETIONS.value,
        metrics=runtime.metrics,
        tracer=runtime.tracer,
        source_limits=config.generation_source_limits,
        on_run_task_done=runtime.on_run_task_done,
    )

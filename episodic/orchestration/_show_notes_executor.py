"""ShowNotesToolExecutor: tool adapter for the show-notes enrichment path.

``ShowNotesToolExecutor`` lets structured orchestration run a planned
``generate_show_notes`` action through ``episodic.generation.show_notes``. It
rejects unsupported actions, passes the host's metrics, clock and tracer to the
generator that it builds, and translates generator failures into orchestration
errors. Callers import the class from ``episodic.orchestration.generation``.
"""

import dataclasses as dc
import typing  # ruff: ignore[unconventional-import-alias]  # Qualified typing names distinguish the module's dense protocol annotations.

from episodic.generation import (
    ShowNotesGenerator,
    ShowNotesGeneratorConfig,
    ShowNotesResult,
)
from episodic.generation.show_notes import ShowNotesResponseFormatError
from episodic.llm.ports import (
    LLMError,
    LLMPort,
    LLMProviderResponseError,
    LLMTransientProviderError,
)
from episodic.logging import log_event as _log_event
from episodic.observability import NoopMetrics, NoopTracer, PerfCounterClock

from ._dto import (
    ActionExecutionResult,
    GenerationOrchestrationConfig,
    GenerationOrchestrationRequest,
    PlannedAction,
)
from ._types import (
    ActionKind,
    ModelTier,
    ShowNotesFormatError,
    ShowNotesGeneratorNotInitializedError,
    ToolExecutionError,
    UnsupportedActionError,
)

if typing.TYPE_CHECKING:
    from episodic.observability import MetricsPort, MonotonicClockPort, TracerPort

    from ._protocols import _ShowNotesGeneratorPort

__all__ = ["ShowNotesToolExecutor"]


_EVENT_PREFIX = "show_notes_tool_executor.execute"
_LLM_PROVIDER_ERROR_EVENTS: dict[type[Exception], str] = {
    LLMTransientProviderError: f"{_EVENT_PREFIX}.transient_provider_error",
    LLMProviderResponseError: f"{_EVENT_PREFIX}.provider_response_error",
    LLMError: f"{_EVENT_PREFIX}.llm_error",
}


def _log_provider_error(
    exc: LLMError,
    context: GenerationOrchestrationRequest,
    action: PlannedAction,
) -> None:
    """Log an LLM provider error with its event name, type, and message."""
    event = _LLM_PROVIDER_ERROR_EVENTS.get(
        type(exc),
        f"{_EVENT_PREFIX}.llm_error",
    )
    _log_event(
        "error",
        event,
        correlation_id=context.correlation_id,
        action_id=action.action_id,
        error_type=type(exc).__name__,
        error=str(exc),
    )


def _handle_generator_error(
    exc: BaseException,
    context: GenerationOrchestrationRequest,
    action: PlannedAction,
) -> typing.Never:
    """Dispatch and raise a generator exception as a tool-layer error."""
    match exc:
        case ToolExecutionError():
            _log_event(
                "error",
                f"{_EVENT_PREFIX}.tool_error",
                correlation_id=context.correlation_id,
                action_id=action.action_id,
            )
            raise exc
        case ShowNotesResponseFormatError():
            _log_event(
                "error",
                f"{_EVENT_PREFIX}.format_error",
                correlation_id=context.correlation_id,
                action_id=action.action_id,
            )
            msg = "show-notes tool returned malformed structured JSON"
            raise ShowNotesFormatError(msg) from exc
        case LLMError():
            _log_provider_error(exc, context, action)
            raise exc
        case _:
            _log_event(
                "error",
                f"{_EVENT_PREFIX}.unexpected_error",
                correlation_id=context.correlation_id,
                action_id=action.action_id,
                error_type=type(exc).__name__,
            )
            msg = "show-notes tool execution failed"
            raise ToolExecutionError(msg) from exc


@dc.dataclass(slots=True, frozen=True)
class ShowNotesToolExecutor:
    """Adapter that runs ``generate_show_notes`` through the show-notes generator.

    Validates planned actions, calls the generator with request context, and
    wraps success as an ``ActionExecutionResult``.

    Parameters
    ----------
    llm : LLMPort
        Provider port wired into a lazily instantiated ``ShowNotesGenerator``
        unless ``generator`` is supplied explicitly.
    config : GenerationOrchestrationConfig
        Configuration supplying execution model, provider operation, token budget,
        and system prompt used when constructing the default generator at init.
    generator : _ShowNotesGeneratorPort or None, optional
        Pre-built generator to reuse without construction. When ``None``,
        ``__post_init__`` attaches a freshly built ``ShowNotesGenerator`` backed by
        ``llm`` and ``config`` so callers never observe deferred field mutation
        afterward.
    metrics : MetricsPort, optional
        Sink for validation and latency metrics from the default generator.
    clock : MonotonicClockPort, optional
        Clock with which the default generator measures latency.
    tracer : TracerPort, optional
        Span sink for the default generator's attempts.
    """

    llm: LLMPort
    config: GenerationOrchestrationConfig
    generator: _ShowNotesGeneratorPort | None = None
    metrics: MetricsPort = dc.field(default_factory=NoopMetrics, kw_only=True)
    clock: MonotonicClockPort = dc.field(default_factory=PerfCounterClock, kw_only=True)
    tracer: TracerPort = dc.field(default_factory=NoopTracer, kw_only=True)

    def __post_init__(self) -> None:
        """Build and store the show-notes generator when none is injected."""
        if self.generator is None:
            object.__setattr__(
                self,
                "generator",
                ShowNotesGenerator(
                    llm=self.llm,
                    metrics=self.metrics,
                    clock=self.clock,
                    tracer=self.tracer,
                    config=ShowNotesGeneratorConfig(
                        model=self.config.execution_model,
                        provider_operation=self.config.execution_provider_operation,
                        token_budget=self.config.execution_token_budget,
                        system_prompt=self.config.execution_system_prompt,
                    ),
                ),
            )

    def _build_generator(self) -> _ShowNotesGeneratorPort:
        """Return the pre-built show-notes generator."""
        if self.generator is None:
            msg = "Show-notes generator was not initialized"
            raise ShowNotesGeneratorNotInitializedError(msg)
        return self.generator

    @staticmethod
    def _validate_action_preconditions(
        action: PlannedAction,
        *,
        correlation_id: str,
    ) -> None:
        """Reject ineligible planned actions by raising ``UnsupportedActionError``."""
        action_kind = str(action.action_kind)
        if action_kind != ActionKind.GENERATE_SHOW_NOTES.value:
            _log_event(
                "error",
                "show_notes_tool_executor.validate.unsupported_action_kind",
                correlation_id=correlation_id,
                action_id=action.action_id,
                action_kind=action_kind,
                expected_action_kind=ActionKind.GENERATE_SHOW_NOTES.value,
            )
            msg = f"Unsupported action kind for show-notes tool: {action.action_kind}"
            raise UnsupportedActionError(msg)
        try:
            normalized_tier = (
                action.model_tier
                if isinstance(action.model_tier, ModelTier)
                else ModelTier(str(action.model_tier).strip())
            )
        except ValueError:
            _log_event(
                "warning",
                "show_notes_tool_executor.validate.invalid_model_tier",
                correlation_id=correlation_id,
                action_id=action.action_id,
                model_tier=str(action.model_tier),
                valid_model_tiers=tuple(tier.value for tier in ModelTier),
            )
            normalized_tier = str(action.model_tier).strip()
        if normalized_tier != ModelTier.EXECUTION:
            _log_event(
                "error",
                "show_notes_tool_executor.validate.unsupported_model_tier",
                correlation_id=correlation_id,
                action_id=action.action_id,
                model_tier=normalized_tier,
                required_model_tier=ModelTier.EXECUTION,
            )
            msg = (
                f"ShowNotesToolExecutor requires ModelTier.EXECUTION; "
                f"got {normalized_tier!r}"
            )
            raise UnsupportedActionError(msg)

    @staticmethod
    async def _invoke_show_notes_generator(
        generator: _ShowNotesGeneratorPort,
        context: GenerationOrchestrationRequest,
        action: PlannedAction,
    ) -> ShowNotesResult:
        """Invoke the show-notes generator and route errors."""
        try:
            return await generator.generate(
                context.script_tei_xml,
                template_structure=context.template_structure,
            )
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception]  # This adapter boundary must translate arbitrary third-party failures.
            _handle_generator_error(exc, context, action)

    async def execute(
        self,
        action: PlannedAction,
        context: GenerationOrchestrationRequest,
    ) -> ActionExecutionResult:
        """Execute the ``generate_show_notes`` tool step for ``action``.

        Parameters
        ----------
        action : PlannedAction
            Planned step constrained to this executor's supported shape.
        context : GenerationOrchestrationRequest
            Correlation-bound script payload and optional template structure.

        Returns
        -------
        ActionExecutionResult
            Normalised tool outcome wrapping model output and summaries.

        Raises
        ------
        UnsupportedActionError
            If the action kind or model tier is unsupported.
        ShowNotesFormatError
            If the provider returns malformed structured show-notes output.
        LLMError
            If the provider or generator reports an LLM failure.
        ToolExecutionError
            If a tool-domain failure propagates or another generator failure
            is translated at the tool boundary.
        """  # ruff: ignore[extraneous-docstring-exception]  # Generator failures are translated by a helper.
        action_kind = str(action.action_kind)
        _log_event(
            "debug",
            "show_notes_tool_executor.execute.start",
            correlation_id=context.correlation_id,
            action_id=action.action_id,
            action_kind=action_kind,
        )
        self._validate_action_preconditions(
            action,
            correlation_id=context.correlation_id,
        )

        generator = self._build_generator()
        result = await self._invoke_show_notes_generator(generator, context, action)

        entry_count = len(result.entries)
        _log_event(
            "info",
            "show_notes_tool_executor.execute.success",
            correlation_id=context.correlation_id,
            action_id=action.action_id,
            entry_count=entry_count,
        )
        noun = "entry" if entry_count == 1 else "entries"
        return ActionExecutionResult(
            action_id=action.action_id,
            action_kind=ActionKind.GENERATE_SHOW_NOTES,
            model_tier=ModelTier.EXECUTION,
            model=result.model,
            summary=f"Generated {entry_count} show-notes {noun}.",
            usage=result.usage,
            provider_call_usage=result.provider_call_usage,
            provider_operation=self.config.execution_provider_operation,
            show_notes_result=result,
        )

"""Granian runtime composition root for the Falcon ASGI service.

The composition root wires request-correlation settings, the logging context
field provider, and warnings for risky trusted-source ranges while building
the API runtime.

``create_app_from_env`` loads environment configuration, builds the database
engine and unit of work, observability, the content graph, the generation
launcher wiring, and the pricing discovery runtime. It then assembles the
``ApiDependencies`` and lifecycle hooks passed to ``create_app``.
"""

import dataclasses as dc
import ipaddress
import os
import typing as typ

import psycopg
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from episodic.canonical.generation_graph_ports import QualityEvaluatorSet
from episodic.canonical.storage import (
    FilesystemObjectStore,
    SqlAlchemyUnitOfWork,
    UnitOfWorkRuntime,
)
from episodic.canonical.storage.database_url import normalize_database_urls
from episodic.generation.episode_run_commands import RunOfferRegistry
from episodic.llm import LLMProviderOperation
from episodic.llm.openai_adapter import (
    OpenAICompatibleLLMAdapter,
    OpenAICompatibleLLMConfig,
    OpenAICompatibleLLMRuntime,
)
from episodic.logging import get_logger, log_warning
from episodic.observability import (
    NoopMetrics,
    NoopTracer,
    PerfCounterClock,
    configure_structured_observability,
)
from episodic.orchestration import LangGraphContentGenerationGraph
from episodic.request_correlation import request_correlation_log_fields

from . import create_app
from .authorization import StaticBearerTokenAuthorization
from .dependencies import ApiDependencies, ReadinessProbe, ShutdownHook, StartupHook
from .generation_runtime import (
    _build_generation_launcher,
    _GenerationLauncherRuntime,
)
from .pricing_runtime import PricingRuntimeDependencies, _build_pricing_runtime
from .runtime_config import (
    RuntimeConfig,
    _load_runtime_config,
)
from .runtime_config import (
    RuntimeConfigurationError as RuntimeConfigurationError,
)

if typ.TYPE_CHECKING:
    from falcon import asgi
    from sqlalchemy.ext.asyncio import AsyncSession

    from episodic.canonical.generation_graph_ports import ContentGenerationGraphPort
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.generation import InProcessGenerationRunLauncher
    from episodic.observability import MetricsPort, TracerPort, ValueMetricsPort
    from episodic.request_correlation import CorrelationSettings

    from .types import UowFactory


@dc.dataclass(frozen=True, slots=True)
class _GenerationAssembly:
    """Composition inputs shared by generation feature wiring."""

    config: RuntimeConfig
    metrics: ValueMetricsPort
    tracer: TracerPort
    content_graph: ContentGenerationGraphPort
    session_factory: async_sessionmaker[AsyncSession]
    uow_factory: UowFactory
    object_store: FilesystemObjectStore
    offers: RunOfferRegistry
    shutdown_hook: ShutdownHook


@dc.dataclass(frozen=True, slots=True)
class _GenerationWiring:
    """Generation runtime features selected from configuration."""

    llm_port: OpenAICompatibleLLMAdapter | None
    launcher: InProcessGenerationRunLauncher | None
    startup_hooks: tuple[StartupHook, ...]
    shutdown_hooks: tuple[ShutdownHook, ...]


GRANIAN_FACTORY_TARGET = "episodic.api.runtime:create_app_from_env"
GRANIAN_INTERFACE = "asgi"
HTTP_BIND_PORT = 8080
_BROAD_TRUSTED_SOURCE_PREFIXLEN = 16

logger = get_logger(__name__)


def _risky_trusted_source_reason(
    network: ipaddress.IPv4Network | ipaddress.IPv6Network,
) -> str | None:
    """Return why a trusted correlation source is risky, or None if acceptable."""
    if network.is_loopback:
        return "loopback"
    if network.prefixlen < _BROAD_TRUSTED_SOURCE_PREFIXLEN:
        return "wider_than_/16"
    return None


def _warn_on_risky_trusted_sources(settings: CorrelationSettings) -> None:
    """Warn through the logging port about broad or loopback trusted sources."""
    for source in settings.trusted_sources:
        network = ipaddress.ip_network(source, strict=False)
        reason = _risky_trusted_source_reason(network)
        if reason is None:
            continue
        log_warning(
            logger,
            "request_correlation_trusted_source_risky source=%s reason=%s",
            source,
            reason,
        )


def _build_llm_port(
    config: RuntimeConfig,
    *,
    tracer: TracerPort | None = None,
    metrics: MetricsPort | None = None,
) -> OpenAICompatibleLLMAdapter | None:
    """Build the environment-configured OpenAI-compatible LLM adapter."""
    if config.llm_base_url is None or config.llm_api_key is None:
        return None
    return OpenAICompatibleLLMAdapter(
        config=OpenAICompatibleLLMConfig(
            base_url=config.llm_base_url,
            api_key=config.llm_api_key,
            provider_operation=LLMProviderOperation.CHAT_COMPLETIONS,
            reasoning_effort=config.llm_reasoning_effort,
            service_tier=config.llm_service_tier,
            token_limit_param=config.llm_token_limit_param,
            timeout_seconds=config.llm_timeout_seconds,
            correlation_header_name=config.correlation.header_name,
        ),
        runtime=OpenAICompatibleLLMRuntime(
            tracer=NoopTracer() if tracer is None else tracer,
            metrics=NoopMetrics() if metrics is None else metrics,
        ),
    )


def _build_database_probe(
    database_url: str,
    *,
    metrics: MetricsPort | None = None,
    tracer: TracerPort | None = None,
) -> tuple[
    ReadinessProbe,
    UowFactory,
    async_sessionmaker[AsyncSession],
    ShutdownHook,
]:
    """Build the database probe, unit-of-work factory, and session factory."""
    async_database_url, probe_connection_kwargs = normalize_database_urls(database_url)
    engine = create_async_engine(async_database_url, pool_pre_ping=True)
    session_factory = async_sessionmaker(
        engine,
        expire_on_commit=False,
    )

    async def check_database() -> bool:
        """Return whether a ``SELECT 1`` query succeeds against the database."""
        try:
            async with (
                await psycopg.AsyncConnection.connect(
                    host=probe_connection_kwargs.get("host"),
                    port=probe_connection_kwargs.get("port"),
                    dbname=probe_connection_kwargs.get("dbname"),
                    user=probe_connection_kwargs.get("user"),
                    password=probe_connection_kwargs.get("password"),
                    sslmode=probe_connection_kwargs.get("sslmode"),
                ) as connection,
                connection.cursor() as cursor,
            ):
                await cursor.execute("SELECT 1")
                await cursor.fetchone()
        except psycopg.Error:
            return False
        return True

    def uow_factory() -> CanonicalUnitOfWork:
        """Create a unit of work bound to the shared session factory."""
        return SqlAlchemyUnitOfWork(
            session_factory,
            runtime=UnitOfWorkRuntime(metrics=metrics, tracer=tracer),
        )

    # The launcher opens usage holds on its own sessions; attaching the
    # factory keeps the four-value probe contract that tests stub.
    typ.cast("typ.Any", uow_factory).session_factory = session_factory

    return (
        ReadinessProbe(name="database", check=check_database),
        uow_factory,
        session_factory,
        engine.dispose,
    )


def _wire_generation(assembly: _GenerationAssembly) -> _GenerationWiring:
    """Build optional generation features and their lifespan hooks."""
    llm_port = _build_llm_port(
        assembly.config,
        tracer=assembly.tracer,
        metrics=assembly.metrics,
    )
    if llm_port is None:
        if os.environ.get("PRICING_EVALUATOR_BINDINGS", "").strip():
            msg = (
                "PRICING_EVALUATOR_BINDINGS cannot take effect without an LLM; "
                "configure OPENAI_BASE_URL and OPENAI_API_KEY or leave "
                "PRICING_EVALUATOR_BINDINGS unset."
            )
            raise RuntimeConfigurationError(msg)
        return _GenerationWiring(
            llm_port=None,
            launcher=None,
            startup_hooks=(),
            shutdown_hooks=(assembly.shutdown_hook,),
        )
    pricing_runtime = _build_pricing_runtime(
        assembly.config,
        PricingRuntimeDependencies(
            assembly.session_factory,
            assembly.metrics,
            assembly.tracer,
        ),
    )
    launcher = _build_generation_launcher(
        assembly.uow_factory,
        llm_port,
        _GenerationLauncherRuntime(
            metrics=assembly.metrics,
            tracer=assembly.tracer,
            content_graph=assembly.content_graph,
            pricing_catalogue=pricing_runtime.catalogue,
            object_store=assembly.object_store,
            on_run_task_done=assembly.offers.release,
        ),
        config=assembly.config,
    )

    async def shutdown_generation() -> None:
        """Stop generation work before closing its provider client."""
        try:
            await launcher.shutdown()
        finally:
            await llm_port.aclose()

    return _GenerationWiring(
        llm_port=llm_port,
        launcher=launcher,
        startup_hooks=pricing_runtime.startup_hooks,
        shutdown_hooks=(
            *pricing_runtime.shutdown_hooks,
            shutdown_generation,
            assembly.shutdown_hook,
        ),
    )


def create_app_from_env() -> asgi.App:  # ruff: ignore[too-many-locals]  # Composition root wiring.
    """Build the Falcon ASGI service from environment configuration."""
    metrics, tracer = configure_structured_observability(
        os.environ.get("EPISODIC_LOG_LEVEL"),
        context_fields=request_correlation_log_fields,
    )
    monotonic_clock = PerfCounterClock()
    config = _load_runtime_config()
    _warn_on_risky_trusted_sources(config.correlation)
    database_probe, uow_factory, session_factory, shutdown_hook = _build_database_probe(
        config.database_url,
        metrics=metrics,
        tracer=tracer,
    )
    object_store = FilesystemObjectStore(config.source_intake_object_store_root)
    content_graph = LangGraphContentGenerationGraph(
        QualityEvaluatorSet(()),
        metrics=metrics,
        monotonic_clock=monotonic_clock,
    )
    offers = RunOfferRegistry()
    wiring = _wire_generation(
        _GenerationAssembly(
            config=config,
            metrics=metrics,
            tracer=tracer,
            content_graph=content_graph,
            session_factory=session_factory,
            uow_factory=uow_factory,
            object_store=object_store,
            offers=offers,
            shutdown_hook=shutdown_hook,
        )
    )
    return create_app(
        ApiDependencies(
            uow_factory=uow_factory,
            object_store=object_store,
            readiness_probes=(database_probe,),
            shutdown_hooks=wiring.shutdown_hooks,
            startup_hooks=wiring.startup_hooks,
            llm_port=wiring.llm_port,
            launcher=wiring.launcher,
            offers=offers,
            generation_source_limits=config.generation_source_limits,
            metrics=metrics,
            tracer=tracer,
            monotonic_clock=monotonic_clock,
            authorization=StaticBearerTokenAuthorization(
                token=config.authorization_bearer_token,
                principal_id=config.authorization_principal_id,
            ),
            accepted_quality_modes=content_graph.accepted_quality_modes(),
            correlation=config.correlation,
        )
    )

"""Granian runtime composition root for the Falcon ASGI service.

The composition root wires request-correlation settings, the logging context
field provider, and warnings for risky trusted-source ranges while building
the API runtime.
"""

import dataclasses as dc
import ipaddress
import os
import typing as typ

import psycopg
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from episodic.canonical.generation_graph_ports import QualityEvaluatorSet
from episodic.canonical.storage import (
    FilesystemObjectStore,
    SqlAlchemyUnitOfWork,
    UnitOfWorkRuntime,
)
from episodic.cost.engine import PricingEngine
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.recorder import CostRecorder
from episodic.generation import (
    InProcessGenerationRunLauncher,
    LLMDraftScriptGenerator,
    LLMDraftScriptGeneratorConfig,
)
from episodic.generation.episode_run_commands import RunOfferRegistry
from episodic.llm import LLMProviderOperation, LLMTokenBudget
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
from .dependencies import ApiDependencies, ReadinessProbe, ShutdownHook
from .runtime_config import (
    RuntimeConfig,
    _load_runtime_config,
)
from .runtime_config import (
    RuntimeConfigurationError as RuntimeConfigurationError,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from falcon import asgi

    from episodic.canonical.generation_graph_ports import (
        ContentGenerationGraphPort,
    )
    from episodic.canonical.object_store import ObjectStorePort
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.llm import LLMPort
    from episodic.observability import MetricsPort, TracerPort, ValueMetricsPort
    from episodic.request_correlation import CorrelationSettings

    from .types import UowFactory


@dc.dataclass(frozen=True, slots=True)
class _GenerationLauncherRuntime:
    """Composition inputs for the in-process generation launcher."""

    metrics: ValueMetricsPort
    tracer: TracerPort
    content_graph: ContentGenerationGraphPort
    object_store: ObjectStorePort | None = None
    on_run_task_done: cabc.Callable[[uuid.UUID], None] | None = None


_SUPPORTED_POSTGRES_DRIVERS = frozenset({"postgres", "postgresql"})
_SUPPORTED_ASYNC_POSTGRES_DRIVERS = frozenset({"asyncpg", "psycopg"})
_DEFAULT_ASYNC_POSTGRES_DRIVER = "psycopg"
GRANIAN_FACTORY_TARGET = "episodic.api.runtime:create_app_from_env"
GRANIAN_INTERFACE = "asgi"
HTTP_BIND_PORT = 8080
_DEFAULT_LLM_PROVIDER_NAME = "openai"
_DRAFT_MAX_INPUT_TOKENS = 32_768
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


class PsycopgConnectKwargs(typ.TypedDict, total=False):
    """Connection kwargs accepted by the database readiness probe."""

    host: str
    port: int
    dbname: str
    user: str
    password: str
    sslmode: str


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
) -> tuple[ReadinessProbe, UowFactory, ShutdownHook]:
    """Build the database readiness probe and unit-of-work factory."""
    async_database_url, probe_connection_kwargs = _normalize_database_urls(database_url)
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
                    **probe_connection_kwargs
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

    return (
        ReadinessProbe(name="database", check=check_database),
        uow_factory,
        engine.dispose,
    )


def _build_generation_launcher(
    uow_factory: UowFactory,
    llm_port: LLMPort,
    runtime: _GenerationLauncherRuntime,
    *,
    config: RuntimeConfig,
) -> InProcessGenerationRunLauncher:
    """Build the no-QA generation-run launcher from configured runtime inputs."""
    # Constructing the catalogue parses every card, so a malformed or ambiguous
    # catalogue fails at startup rather than mid-run.
    pricing_catalogue = FilePricingCatalogue(config.pricing_snapshot_directory)

    def _cost_recorder(uow: CanonicalUnitOfWork) -> CostRecorder:
        """Build a cost recorder over the unit of work's cost stores."""
        return CostRecorder(
            ledger=uow.cost_ledger,
            snapshots=uow.pricing_snapshots,
            pricing_catalogue=pricing_catalogue,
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
        lease=config.generation_run_lease,
        source_limits=config.generation_source_limits,
        on_run_task_done=runtime.on_run_task_done,
    )


def _normalize_database_urls(database_url: str) -> tuple[URL, PsycopgConnectKwargs]:
    """Build async-engine and sync-probe URLs from one operator-facing setting."""
    url = make_url(database_url)
    base_driver, separator, driver = url.drivername.partition("+")
    if base_driver not in _SUPPORTED_POSTGRES_DRIVERS:
        msg = (
            "DATABASE_URL must use PostgreSQL, for example "
            "postgresql://..., postgresql+asyncpg://..., or "
            "postgresql+psycopg://...."
        )
        raise RuntimeError(msg)

    if not separator:
        async_driver = _DEFAULT_ASYNC_POSTGRES_DRIVER
    elif driver in _SUPPORTED_ASYNC_POSTGRES_DRIVERS:
        async_driver = driver
    else:
        msg = (
            "DATABASE_URL async drivers must be one of asyncpg or psycopg "
            f"(got {url.drivername!r})."
        )
        raise RuntimeError(msg)

    normalized_driver = "postgresql"
    async_database_url = url.set(drivername=f"{normalized_driver}+{async_driver}")
    probe_database_url = url.set(drivername=normalized_driver)
    return async_database_url, _psycopg_connection_kwargs(probe_database_url)


def _query_param_scalar(value: str | tuple[str, ...]) -> str:
    """Return a query-parameter value as a plain comma-joined string."""
    return ",".join(value) if isinstance(value, tuple) else value


def _apply_query_connect_overrides(
    probe_kwargs: PsycopgConnectKwargs, url: URL
) -> None:
    """Apply psycopg connection kwargs that SQLAlchemy stores in the query."""
    if host := url.query.get("host"):
        probe_kwargs["host"] = _query_param_scalar(host)
    if port := url.query.get("port"):
        probe_kwargs["port"] = int(_query_param_scalar(port))
    if sslmode := url.query.get("sslmode"):
        probe_kwargs["sslmode"] = _query_param_scalar(sslmode)


def _psycopg_connection_kwargs(url: URL) -> PsycopgConnectKwargs:
    """Return Psycopg connection kwargs without rendering secrets into a URL."""
    connection_kwargs = url.translate_connect_args(
        username="user",
        database="dbname",
    )
    probe_kwargs = PsycopgConnectKwargs()
    if value := connection_kwargs.get("host"):
        probe_kwargs["host"] = value
    if value := connection_kwargs.get("dbname"):
        probe_kwargs["dbname"] = value
    if value := connection_kwargs.get("user"):
        probe_kwargs["user"] = value
    if value := connection_kwargs.get("password"):
        probe_kwargs["password"] = value
    if port := connection_kwargs.get("port"):
        probe_kwargs["port"] = int(port)
    _apply_query_connect_overrides(probe_kwargs, url)
    return probe_kwargs


def create_app_from_env() -> asgi.App:  # ruff: ignore[too-many-locals]  # Composition root wiring.
    """Build the Falcon ASGI service from environment configuration."""
    metrics, tracer = configure_structured_observability(
        os.environ.get("EPISODIC_LOG_LEVEL"),
        context_fields=request_correlation_log_fields,
    )
    monotonic_clock = PerfCounterClock()
    config = _load_runtime_config()
    _warn_on_risky_trusted_sources(config.correlation)
    database_probe, uow_factory, shutdown_hook = _build_database_probe(
        config.database_url,
        metrics=metrics,
        tracer=tracer,
    )
    object_store = FilesystemObjectStore(config.source_intake_object_store_root)
    llm_port = _build_llm_port(config, tracer=tracer, metrics=metrics)
    content_graph = LangGraphContentGenerationGraph(
        QualityEvaluatorSet(()),
        metrics=metrics,
        monotonic_clock=monotonic_clock,
    )
    offers = RunOfferRegistry()
    if llm_port is None:
        launcher = None
        shutdown_hooks = (shutdown_hook,)
    else:
        launcher = _build_generation_launcher(
            uow_factory,
            llm_port,
            _GenerationLauncherRuntime(
                metrics=metrics,
                tracer=tracer,
                content_graph=content_graph,
                object_store=object_store,
                on_run_task_done=offers.release,
            ),
            config=config,
        )

        async def shutdown_generation() -> None:
            """Stop generation work before closing its provider client."""
            try:
                await launcher.shutdown()
            finally:
                await llm_port.aclose()

        shutdown_hooks = (shutdown_generation, shutdown_hook)
    return create_app(
        ApiDependencies(
            uow_factory=uow_factory,
            object_store=object_store,
            readiness_probes=(database_probe,),
            shutdown_hooks=shutdown_hooks,
            llm_port=llm_port,
            launcher=launcher,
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

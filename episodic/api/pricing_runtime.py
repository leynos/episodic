"""Composition root for runtime pricing-source discovery.

`_build_pricing_runtime` loads the optional evaluator bindings file, assembles
the discovering catalogue, the revision ledger, the HTTP document fetcher, and
the background refresher, and returns the lifecycle hooks the API application
runs during ASGI startup and shutdown. With ``autostart=False`` the hooks do
not launch the background loop, so a behavioural harness can drive
``refresher.run_pass()`` directly.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import random
import typing as typ

from episodic.cost.discovering_catalogue import DiscoveringPricingCatalogue
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.pricing_catalogue.evaluator_bindings import (
    load_evaluator_bindings,
)
from episodic.cost.pricing_catalogue.http_fetcher import HttpPricingDocumentFetcher
from episodic.cost.pricing_discovery import Sla4OaiPricingSource
from episodic.cost.pricing_discovery_observation import (
    PricingDiscoveryObservation,
    PricingRefreshObserver,
)
from episodic.cost.pricing_refresh_state import (
    DEFAULT_TRANSIENT_INITIAL_BACKOFF_SECONDS,
)
from episodic.cost.pricing_refresher import (
    PricingDiscoveryRefresher,
    RefreshPolicy,
    RefreshRuntime,
)
from episodic.cost.storage.pricing_revision_ledger import (
    PricingRevisionLedgerOptions,
    SqlAlchemyPricingRevisionLedger,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncSession

    from episodic.api.dependencies import ShutdownHook, StartupHook
    from episodic.api.runtime_config import RuntimeConfig
    from episodic.cost.ports import PricingCataloguePort
    from episodic.cost.pricing_discovery_ports import (
        EvaluatorPricingBinding,
        PricingDocumentFetcherPort,
    )
    from episodic.observability import TracerPort, ValueMetricsPort

    from .pricing_settings import PricingDiscoverySettings

    type SessionFactory = cabc.Callable[[], AsyncSession]

_SHUTDOWN_TIMEOUT_SECONDS = 5.0


@dc.dataclass(frozen=True, slots=True)
class _PricingRuntime:
    """Composed pricing catalogue, refresher, and lifecycle hooks.

    Attributes
    ----------
    catalogue : PricingCataloguePort
        Catalogue injected into the generation launcher.
    refresher : PricingDiscoveryRefresher
        Refresher the start-up hook runs and the harness drives directly.
    startup_hooks : tuple[StartupHook, ...]
        Hooks that launch background discovery during ASGI startup.
    shutdown_hooks : tuple[ShutdownHook, ...]
        Hooks that stop background discovery before the database disposes.
    """

    catalogue: PricingCataloguePort
    refresher: PricingDiscoveryRefresher
    startup_hooks: tuple[StartupHook, ...]
    shutdown_hooks: tuple[ShutdownHook, ...]


@dc.dataclass(slots=True)
class _TaskHolder:
    """Mutable holder keeping a strong reference to the refresher task."""

    task: asyncio.Task[None] | None = None


def _load_bindings(
    settings: PricingDiscoverySettings,
) -> tuple[EvaluatorPricingBinding, ...]:
    """Load configured evaluator bindings or return an empty tuple."""
    if settings.bindings_file is None:
        return ()
    return load_evaluator_bindings(settings.bindings_file)


@typ.runtime_checkable
class _ClosableFetcher(typ.Protocol):
    """Document fetcher that owns an HTTP client needing shutdown."""

    def aclose(self) -> cabc.Awaitable[None]:
        """Close the adapter's underlying client."""
        raise NotImplementedError


@dc.dataclass(frozen=True, slots=True)
class PricingRuntimeDependencies:
    """Runtime collaborators and launch behaviour for pricing discovery.

    Attributes
    ----------
    session_factory : SessionFactory
        Factory opening the short transactions used by the revision ledger.
    metrics : ValueMetricsPort
        Sink receiving discovery counters and latencies.
    tracer : TracerPort
        Sink receiving discovery spans.
    autostart : bool
        Whether start-up hooks launch the background refresher loop.
    document_fetcher : PricingDocumentFetcherPort or None
        Optional document fetcher; defaults to the HTTP adapter configured by
        ``config.pricing_discovery``.
    clock : collections.abc.Callable[[], datetime.datetime] or None
        Optional UTC clock; defaults to the system clock.
    sleep : collections.abc.Callable[[float], collections.abc.Awaitable[None]] or None
        Optional retry sleep; defaults to ``asyncio.sleep``.
    rng : random.Random or None
        Optional jitter source; defaults to a fresh pseudo-random generator.
    """

    session_factory: SessionFactory
    metrics: ValueMetricsPort
    tracer: TracerPort
    autostart: bool = True
    document_fetcher: PricingDocumentFetcherPort | None = None
    clock: cabc.Callable[[], dt.datetime] | None = None
    sleep: cabc.Callable[[float], cabc.Awaitable[None]] | None = None
    rng: random.Random | None = None


def _build_pricing_runtime(
    config: RuntimeConfig,
    dependencies: PricingRuntimeDependencies,
) -> _PricingRuntime:
    """Build the pricing discovery runtime and its lifecycle hooks.

    Parameters
    ----------
    config : RuntimeConfig
        Validated runtime configuration naming the pricing snapshot directory
        and carrying the pricing-discovery settings.
    dependencies : PricingRuntimeDependencies
        Injected collaborators and whether to start the refresher.

    Returns
    -------
    _PricingRuntime
        Composed catalogue, refresher, and startup and shutdown hooks.
    """
    settings = config.pricing_discovery
    bindings = _load_bindings(settings)
    catalogue = DiscoveringPricingCatalogue(
        FilePricingCatalogue(config.pricing_snapshot_directory),
        bindings,
    )
    ledger = SqlAlchemyPricingRevisionLedger(
        dependencies.session_factory,
        options=PricingRevisionLedgerOptions(
            metrics=dependencies.metrics,
            tracer=dependencies.tracer,
        ),
    )
    observation = PricingDiscoveryObservation(
        tracer=dependencies.tracer,
        metrics=dependencies.metrics,
    )
    fetcher = _document_fetcher(settings, dependencies.document_fetcher)
    sources = tuple(
        Sla4OaiPricingSource(binding, fetcher, observation=observation)
        for binding in bindings
    )
    refresher = PricingDiscoveryRefresher(
        catalogue,
        sources,
        ledger,
        runtime=_refresh_runtime(settings, dependencies, observation),
    )
    startup_hooks, shutdown_hooks = _lifecycle_hooks(
        refresher,
        fetcher,
        autostart=dependencies.autostart,
    )
    return _PricingRuntime(
        catalogue=catalogue,
        refresher=refresher,
        startup_hooks=startup_hooks,
        shutdown_hooks=shutdown_hooks,
    )


def _document_fetcher(
    settings: PricingDiscoverySettings,
    injected: PricingDocumentFetcherPort | None,
) -> PricingDocumentFetcherPort:
    """Return the injected fetcher or build the configured HTTP adapter."""
    if injected is not None:
        return injected
    ca_bundle = None if settings.ca_bundle is None else str(settings.ca_bundle)
    return HttpPricingDocumentFetcher(ca_bundle=ca_bundle)


def _refresh_runtime(
    settings: PricingDiscoverySettings,
    dependencies: PricingRuntimeDependencies,
    observation: PricingDiscoveryObservation,
) -> RefreshRuntime:
    """Build the refresher policy, clock, and observation services."""
    refresh_seconds = settings.refresh_interval_seconds
    # Keep the default backoff for normal intervals, but cap it at a shorter
    # refresh interval so documented settings like refresh=10 still construct.
    transient_backoff = min(
        DEFAULT_TRANSIENT_INITIAL_BACKOFF_SECONDS,
        float(refresh_seconds),
    )
    return RefreshRuntime(
        policy=RefreshPolicy(
            refresh_interval_seconds=refresh_seconds,
            discovery_timeout_seconds=settings.timeout_seconds,
            max_staleness_seconds=settings.max_staleness_seconds,
            max_revisions_per_day=settings.max_revisions_per_day,
            transient_initial_backoff_seconds=transient_backoff,
        ),
        metrics=dependencies.metrics,
        clock=dependencies.clock or (lambda: dt.datetime.now(dt.UTC)),
        sleep=dependencies.sleep or asyncio.sleep,
        rng=dependencies.rng or random.Random(),  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Start jitter is not a security decision.
        observation=observation,
        observer=PricingRefreshObserver(observation),
    )


def _lifecycle_hooks(
    refresher: PricingDiscoveryRefresher,
    fetcher: PricingDocumentFetcherPort,
    *,
    autostart: bool,
) -> tuple[tuple[StartupHook, ...], tuple[ShutdownHook, ...]]:
    """Build start-up and shutdown hooks for the discovery stack."""
    holder = _TaskHolder()

    async def start_refresher() -> None:  # ruff: ignore[unused-async]  # StartupHook requires an awaitable.
        """Launch the refresher loop and keep a strong reference to the task."""
        if holder.task is None:
            holder.task = refresher.start()

    async def stop_refresher() -> None:
        """Cancel the refresher task, wait a bounded time, then close HTTP."""
        task = holder.task
        holder.task = None
        if task is not None:
            task.cancel()
            try:
                async with asyncio.timeout(_SHUTDOWN_TIMEOUT_SECONDS):
                    await asyncio.wait((task,))
            except TimeoutError:
                pass
        if isinstance(fetcher, _ClosableFetcher):
            await fetcher.aclose()

    startup_hooks: tuple[StartupHook, ...] = (start_refresher,) if autostart else ()
    shutdown_hooks: tuple[ShutdownHook, ...] = (stop_refresher,)
    return startup_hooks, shutdown_hooks

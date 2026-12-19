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
import os
import pathlib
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

from .runtime_config import RuntimeConfigurationError, _optional_positive_int

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncSession

    from episodic.api.dependencies import ShutdownHook, StartupHook
    from episodic.api.runtime_config import RuntimeConfig
    from episodic.cost.ports import PricingCataloguePort
    from episodic.cost.pricing_discovery_ports import EvaluatorPricingBinding
    from episodic.observability import TracerPort, ValueMetricsPort

    type SessionFactory = cabc.Callable[[], AsyncSession]

_SHUTDOWN_TIMEOUT_SECONDS = 5.0
_BINDINGS_SETTING = "PRICING_EVALUATOR_BINDINGS"
_CA_BUNDLE_SETTING = "PRICING_DISCOVERY_CA_BUNDLE"
_DEFAULT_REFRESH_SECONDS = 3600
_DEFAULT_TIMEOUT_SECONDS = 30
_DEFAULT_MAX_STALENESS_SECONDS = 86_400
_DEFAULT_MAX_REVISIONS_PER_DAY = 6


@dc.dataclass(frozen=True, slots=True)
class PricingDiscoverySettings:
    """Validated pricing-discovery settings read from the environment.

    Attributes
    ----------
    bindings_file : pathlib.Path or None
        Optional evaluator bindings YAML file.
    refresh_interval_seconds : int
        Nominal delay between successful refreshes.
    timeout_seconds : int
        Deadline covering one binding's fetch chain.
    max_staleness_seconds : int
        Limit after which a stale binding is logged as an error.
    max_revisions_per_day : int
        Churn-breaker limit for revisions effective in one rolling day.
    ca_bundle : pathlib.Path or None
        Optional private certificate authority bundle.
    """

    bindings_file: pathlib.Path | None
    refresh_interval_seconds: int
    timeout_seconds: int
    max_staleness_seconds: int
    max_revisions_per_day: int
    ca_bundle: pathlib.Path | None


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


def _optional_path(
    environment: cabc.Mapping[str, str],
    name: str,
) -> pathlib.Path | None:
    """Return an optional path setting, treating blank text as unset."""
    raw = environment.get(name, "").strip()
    return pathlib.Path(raw) if raw else None


def _load_pricing_settings(
    environment: cabc.Mapping[str, str] | None = None,
) -> PricingDiscoverySettings:
    """Read and validate pricing-discovery settings from the environment.

    Parameters
    ----------
    environment : collections.abc.Mapping[str, str] or None, optional
        Environment mapping; defaults to ``os.environ``.

    Returns
    -------
    PricingDiscoverySettings
        Validated settings.

    Raises
    ------
    RuntimeConfigurationError
        If a numeric setting is not a positive integer or the timeout and
        staleness settings contradict the refresh interval.
    """
    env = os.environ if environment is None else environment
    refresh = _optional_positive_int(
        env,
        "PRICING_DISCOVERY_REFRESH_SECONDS",
        _DEFAULT_REFRESH_SECONDS,
    )
    timeout = _optional_positive_int(
        env,
        "PRICING_DISCOVERY_TIMEOUT_SECONDS",
        _DEFAULT_TIMEOUT_SECONDS,
    )
    max_staleness = _optional_positive_int(
        env,
        "PRICING_DISCOVERY_MAX_STALENESS_SECONDS",
        _DEFAULT_MAX_STALENESS_SECONDS,
    )
    max_revisions = _optional_positive_int(
        env,
        "PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY",
        _DEFAULT_MAX_REVISIONS_PER_DAY,
    )
    if timeout >= refresh:
        msg = (
            "PRICING_DISCOVERY_TIMEOUT_SECONDS must be less than "
            "PRICING_DISCOVERY_REFRESH_SECONDS."
        )
        raise RuntimeConfigurationError(msg)
    if max_staleness < refresh:
        msg = (
            "PRICING_DISCOVERY_MAX_STALENESS_SECONDS must be at least "
            "PRICING_DISCOVERY_REFRESH_SECONDS."
        )
        raise RuntimeConfigurationError(msg)
    return PricingDiscoverySettings(
        bindings_file=_optional_path(env, _BINDINGS_SETTING),
        refresh_interval_seconds=refresh,
        timeout_seconds=timeout,
        max_staleness_seconds=max_staleness,
        max_revisions_per_day=max_revisions,
        ca_bundle=_optional_path(env, _CA_BUNDLE_SETTING),
    )


def _load_bindings(
    settings: PricingDiscoverySettings,
) -> tuple[EvaluatorPricingBinding, ...]:
    """Load configured evaluator bindings or return an empty tuple."""
    if settings.bindings_file is None:
        return ()
    return load_evaluator_bindings(settings.bindings_file)


@dc.dataclass(frozen=True, slots=True)
class PricingRuntimeDependencies:
    """Runtime collaborators and launch behaviour for pricing discovery."""

    session_factory: SessionFactory
    metrics: ValueMetricsPort
    tracer: TracerPort
    autostart: bool = True


def _build_pricing_runtime(
    config: RuntimeConfig,
    dependencies: PricingRuntimeDependencies,
) -> _PricingRuntime:
    """Build the pricing discovery runtime and its lifecycle hooks.

    Parameters
    ----------
    config : RuntimeConfig
        Validated runtime configuration naming the pricing snapshot directory.
    dependencies : PricingRuntimeDependencies
        Session factory, telemetry sinks, and whether to start the refresher.

    Returns
    -------
    _PricingRuntime
        Composed catalogue, refresher, and startup and shutdown hooks.
    """
    settings = _load_pricing_settings()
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
    fetcher = _document_fetcher(settings)
    sources = tuple(
        Sla4OaiPricingSource(binding, fetcher, observation=observation)
        for binding in bindings
    )
    refresher = PricingDiscoveryRefresher(
        catalogue,
        sources,
        ledger,
        runtime=_refresh_runtime(settings, dependencies.metrics, observation),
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


def _document_fetcher(settings: PricingDiscoverySettings) -> HttpPricingDocumentFetcher:
    """Build the HTTP fetcher with the configured optional CA bundle."""
    ca_bundle = None if settings.ca_bundle is None else str(settings.ca_bundle)
    return HttpPricingDocumentFetcher(ca_bundle=ca_bundle)


def _refresh_runtime(
    settings: PricingDiscoverySettings,
    metrics: ValueMetricsPort,
    observation: PricingDiscoveryObservation,
) -> RefreshRuntime:
    """Build the refresher policy, clock, and observation services."""
    return RefreshRuntime(
        policy=RefreshPolicy(
            refresh_interval_seconds=settings.refresh_interval_seconds,
            discovery_timeout_seconds=settings.timeout_seconds,
            max_staleness_seconds=settings.max_staleness_seconds,
            max_revisions_per_day=settings.max_revisions_per_day,
        ),
        metrics=metrics,
        clock=lambda: dt.datetime.now(dt.UTC),
        sleep=asyncio.sleep,
        rng=random.Random(),  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Start jitter is not a security decision.
        observation=observation,
    )


def _lifecycle_hooks(
    refresher: PricingDiscoveryRefresher,
    fetcher: HttpPricingDocumentFetcher,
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
        await fetcher.aclose()

    startup_hooks: tuple[StartupHook, ...] = (start_refresher,) if autostart else ()
    shutdown_hooks: tuple[ShutdownHook, ...] = (stop_refresher,)
    return startup_hooks, shutdown_hooks

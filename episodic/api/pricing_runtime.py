"""Composition root for runtime pricing-source discovery.

`_build_pricing_runtime` assembles the discovering catalogue, the revision
ledger, and the background refresher, and returns the lifecycle hooks the API
application runs during ASGI startup and shutdown. With ``autostart=False``
the hooks do not launch the background loop, so a behavioural harness can
drive ``refresher.run_pass()`` directly.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import random
import typing as typ

from episodic.cost.discovering_catalogue import DiscoveringPricingCatalogue
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.pricing_refresher import PricingDiscoveryRefresher, RefreshPolicy
from episodic.cost.storage.pricing_revision_ledger import (
    SqlAlchemyPricingRevisionLedger,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncSession

    from episodic.api.dependencies import ShutdownHook, StartupHook
    from episodic.api.runtime_config import RuntimeConfig
    from episodic.cost.ports import PricingCataloguePort
    from episodic.observability import TracerPort, ValueMetricsPort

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


# pylint: disable-next=too-many-arguments  # Composition root binds independent runtime services.
def _build_pricing_runtime(  # ruff: ignore[too-many-arguments]  # Composition root binds independent runtime services.
    config: RuntimeConfig,
    session_factory: SessionFactory,
    metrics: ValueMetricsPort,
    tracer: TracerPort,
    *,
    autostart: bool = True,
) -> _PricingRuntime:
    """Build the pricing discovery runtime and its lifecycle hooks.

    Parameters
    ----------
    config : RuntimeConfig
        Validated runtime configuration naming the pricing snapshot directory.
    session_factory : collections.abc.Callable[[], AsyncSession]
        Session factory the revision ledger opens short transactions from.
    metrics : ValueMetricsPort
        Metrics sink for refresher and snapshot-store telemetry.
    tracer : TracerPort
        Trace sink forwarded to the snapshot-store telemetry wrapper.
    autostart : bool, optional
        Whether the start-up hook launches the background refresher loop.

    Returns
    -------
    _PricingRuntime
        Composed catalogue, refresher, and startup and shutdown hooks.
    """
    rate_cards = FilePricingCatalogue(config.pricing_snapshot_directory)
    catalogue = DiscoveringPricingCatalogue(rate_cards, ())
    ledger = SqlAlchemyPricingRevisionLedger(
        session_factory,
        metrics=metrics,
        tracer=tracer,
    )
    refresher = PricingDiscoveryRefresher(
        catalogue,
        ledger,
        policy=RefreshPolicy(),
        metrics=metrics,
        clock=lambda: dt.datetime.now(dt.UTC),
        sleep=asyncio.sleep,
        rng=random.Random(),  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Start jitter is not a security decision.
    )
    holder = _TaskHolder()

    async def start_refresher() -> None:  # ruff: ignore[unused-async]  # StartupHook requires an awaitable.
        """Launch the refresher loop and keep a strong reference to the task."""
        if holder.task is None:
            holder.task = refresher.start()

    async def stop_refresher() -> None:
        """Cancel the refresher task and wait a bounded time for it to stop."""
        task = holder.task
        holder.task = None
        if task is None:
            return
        task.cancel()
        try:
            async with asyncio.timeout(_SHUTDOWN_TIMEOUT_SECONDS):
                await asyncio.wait((task,))
        except TimeoutError:
            pass

    startup_hooks: tuple[StartupHook, ...] = (start_refresher,) if autostart else ()
    shutdown_hooks: tuple[ShutdownHook, ...] = (stop_refresher,)
    return _PricingRuntime(
        catalogue=catalogue,
        refresher=refresher,
        startup_hooks=startup_hooks,
        shutdown_hooks=shutdown_hooks,
    )

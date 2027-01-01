"""Typed command contexts for executing one recovery maintenance request."""

import dataclasses as dc
import typing as typ

from episodic.cost.pricing_catalogue import (  # ruff: ignore[typing-only-first-party-import] - dataclass annotations are evaluated at runtime.
    FilePricingCatalogue,
)
from episodic.maintenance.run_recovery_settings import (
    AlertSettings,
    RecoverySettings,
)
from episodic.observability import (
    NoopTracer,
    NoopValueMetrics,
    TracerPort,
    ValueMetricsPort,
)
from episodic.runtime_providers import Clock, utc_now

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncSession

type SessionFactory = cabc.Callable[[], AsyncSession]


@dc.dataclass(frozen=True, slots=True)
class RunContext:
    """Shared command inputs for executing one parsed request.

    Attributes
    ----------
    settings : RecoverySettings | AlertSettings
        Validated command settings.
    session_factory : SessionFactory | None
        Session factory for database-backed requests, absent for alert-test.
    metrics : ValueMetricsPort
        Metrics port for the service and units of work.
    tracer : TracerPort
        Tracer port for units of work.
    catalogue : FilePricingCatalogue | None
        Pricing catalogue for sweep cost recording, absent for alert-test.
    heartbeat_start_timeout_seconds : float | None
        Test override for the heartbeat start budget.
    alert_phase_timeout_seconds : float | None
        Test override for the shared publish and finish budget.
    clock : Clock
        Clock supplying sweep, claim, and delivery-test instants.
    """

    settings: RecoverySettings | AlertSettings
    session_factory: SessionFactory | None = None
    metrics: ValueMetricsPort = dc.field(default_factory=NoopValueMetrics)
    tracer: TracerPort = dc.field(default_factory=NoopTracer)
    catalogue: FilePricingCatalogue | None = None
    heartbeat_start_timeout_seconds: float | None = None
    alert_phase_timeout_seconds: float | None = None
    clock: Clock = utc_now

    def sweep_context(self) -> SweepContext:
        """Return the typed context for a recovery sweep.

        Returns
        -------
        SweepContext
            Context carrying validated recovery settings by the database.

        Raises
        ------
        RuntimeError
            If recovery settings, a session factory, or a pricing catalogue
            are missing.
        """
        if not isinstance(self.settings, RecoverySettings):
            msg = "sweep requires recovery settings."
            raise RuntimeError(msg)  # ruff: ignore[type-check-without-type-error]  # Callers depend on the documented RuntimeError contract.
        if self.session_factory is None:
            msg = "sweep requires a database session factory."
            raise RuntimeError(msg)
        if self.catalogue is None:
            msg = "sweep requires a pricing catalogue."
            raise RuntimeError(msg)
        return SweepContext(
            settings=self.settings,
            session_factory=self.session_factory,
            catalogue=self.catalogue,
            metrics=self.metrics,
            tracer=self.tracer,
            clock=self.clock,
            heartbeat_start_timeout_seconds=self.heartbeat_start_timeout_seconds,
            alert_phase_timeout_seconds=self.alert_phase_timeout_seconds,
        )

    def fail_pending_context(self) -> FailPendingContext:
        """Return the typed context for failing one pending run.

        Returns
        -------
        FailPendingContext
            Context carrying the database session factory.

        Raises
        ------
        RuntimeError
            If no session factory is configured.
        """
        if self.session_factory is None:
            msg = "fail-pending requires a database session factory."
            raise RuntimeError(msg)
        return FailPendingContext(
            session_factory=self.session_factory,
            metrics=self.metrics,
            tracer=self.tracer,
            clock=self.clock,
        )

    def alert_test_context(self) -> AlertTestContext:
        """Return the typed context for a database-free delivery test.

        Returns
        -------
        AlertTestContext
            Context carrying validated alerting settings.

        Raises
        ------
        RuntimeError
            If alerting settings are missing.
        """
        if not isinstance(self.settings, AlertSettings):
            msg = "alert-test requires alert settings."
            raise RuntimeError(msg)  # ruff: ignore[type-check-without-type-error]  # Callers depend on the documented RuntimeError contract.
        return AlertTestContext(
            settings=self.settings,
            clock=self.clock,
            heartbeat_start_timeout_seconds=self.heartbeat_start_timeout_seconds,
            alert_phase_timeout_seconds=self.alert_phase_timeout_seconds,
        )


@dc.dataclass(frozen=True, slots=True)
class SweepContext:
    """Validated inputs for one recovery sweep.

    Attributes
    ----------
    settings : RecoverySettings
        Validated recovery settings.
    session_factory : SessionFactory
        Session factory for the database-backed sweep.
    catalogue : FilePricingCatalogue
        Pricing catalogue used for cost recording.
    metrics : ValueMetricsPort
        Metrics port for the service and units of work.
    tracer : TracerPort
        Tracer port for units of work.
    clock : Clock
        Clock supplying sweep and claim instants.
    heartbeat_start_timeout_seconds : float | None
        Test override for the heartbeat start budget.
    alert_phase_timeout_seconds : float | None
        Test override for the shared publish and finish budget.
    """

    settings: RecoverySettings
    session_factory: SessionFactory
    catalogue: FilePricingCatalogue
    metrics: ValueMetricsPort = dc.field(default_factory=NoopValueMetrics)
    tracer: TracerPort = dc.field(default_factory=NoopTracer)
    clock: Clock = utc_now
    heartbeat_start_timeout_seconds: float | None = None
    alert_phase_timeout_seconds: float | None = None


@dc.dataclass(frozen=True, slots=True)
class FailPendingContext:
    """Validated inputs for failing one abandoned pending run.

    Attributes
    ----------
    session_factory : SessionFactory
        Session factory for the database-backed remedy.
    metrics : ValueMetricsPort
        Metrics port for the unit of work.
    tracer : TracerPort
        Tracer port for the unit of work.
    clock : Clock
        Clock supplying the claim and failure instants.
    """

    session_factory: SessionFactory
    metrics: ValueMetricsPort = dc.field(default_factory=NoopValueMetrics)
    tracer: TracerPort = dc.field(default_factory=NoopTracer)
    clock: Clock = utc_now


@dc.dataclass(frozen=True, slots=True)
class AlertTestContext:
    """Validated inputs for the database-free alert delivery test.

    Attributes
    ----------
    settings : AlertSettings
        Validated alerting settings.
    clock : Clock
        Clock supplying the delivery test's evaluation instant.
    heartbeat_start_timeout_seconds : float | None
        Test override for the heartbeat start budget.
    alert_phase_timeout_seconds : float | None
        Test override for the shared publish and finish budget.
    """

    settings: AlertSettings
    clock: Clock = utc_now
    heartbeat_start_timeout_seconds: float | None = None
    alert_phase_timeout_seconds: float | None = None


__all__ = [
    "AlertTestContext",
    "FailPendingContext",
    "RunContext",
    "SessionFactory",
    "SweepContext",
]

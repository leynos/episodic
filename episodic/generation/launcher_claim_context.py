"""Runtime views a generation-run claimer consumes.

:class:`ClaimerRuntime` is the live structural view the launcher satisfies,
reading each collaborator from its host at use time. :class:`ClaimerContext`
is the frozen, value-backed alternative a test or a direct caller can construct
without a launcher.
"""

import dataclasses as dc
import datetime as dt
import typing as typ

from episodic.generation.launcher_claim_defaults import (
    DEFAULT_RECONCILE_TIMEOUT_SECONDS,
)
from episodic.generation.launcher_deadline import LeaseSettings
from episodic.generation.launcher_support import (
    Clock,
    GenerationSourceLimits,
    SequentialDraftIds,
)
from episodic.observability import (
    MonotonicClockPort,
    NoopValueMetrics,
    PerfCounterClock,
    ValueMetricsPort,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.generation.draft_script import DraftScriptGenerator
from episodic.generation.launcher_support import (
    DraftIdFactoryFactory,
    GenerationSourceLoader,
)


class ClaimerRuntime(typ.Protocol):
    """Live claim-stage collaborators consulted at their use sites.

    Properties rather than values keep the component's reads aligned with the
    pre-split launcher, which read each field when it reached that stage.
    """

    @property
    def uow_factory(self) -> cabc.Callable[[], CanonicalUnitOfWork]:
        """Factory for the detached units of work used by claim and hydration."""

    @property
    def draft_generator(self) -> DraftScriptGenerator:
        """Generator invoked with the hydrated draft request."""

    @property
    def source_loader(self) -> GenerationSourceLoader:
        """Loader that bounds and hydrates canonical source documents."""

    @property
    def clock(self) -> Clock:
        """Clock for claim timestamps, events, and draft requests."""

    @property
    def source_limits(self) -> GenerationSourceLimits:
        """Count and byte bounds applied to the source bundle."""

    @property
    def metrics(self) -> ValueMetricsPort:
        """Sink for QA-bypass and draft-latency metrics."""

    @property
    def monotonic_clock(self) -> MonotonicClockPort:
        """Clock used to measure draft-generation latency."""

    @property
    def draft_id_factory_factory(self) -> DraftIdFactoryFactory:
        """Factory for the per-request TEI identifier generator."""

    @property
    def lease(self) -> LeaseSettings:
        """Lease settings used for the started run's claim."""

    @property
    def reconcile_timeout_seconds(self) -> float:
        """Maximum time a cancelled claim waits for reconciliation."""


@dc.dataclass(frozen=True, slots=True)
class ClaimerContext:
    """Value-backed claimer runtime for direct construction and tests.

    Attributes
    ----------
    uow_factory : cabc.Callable[[], CanonicalUnitOfWork]
        Factory for the detached units of work used by claim and hydration.
    draft_generator : DraftScriptGenerator
        Generator invoked with the hydrated draft request.
    source_loader : GenerationSourceLoader
        Loader that bounds and hydrates canonical source documents.
    clock : Clock
        Clock for claim timestamps, events, and draft requests.
    source_limits : GenerationSourceLimits
        Count and byte bounds applied to the source bundle.
    metrics : ValueMetricsPort
        Sink for QA-bypass and draft-latency metrics.
    monotonic_clock : MonotonicClockPort
        Clock used to measure draft-generation latency.
    draft_id_factory_factory : DraftIdFactoryFactory
        Factory for the per-request TEI identifier generator.
    lease : LeaseSettings
        Lease length and margin used for the started run's claim and deadline.
    """

    uow_factory: cabc.Callable[[], CanonicalUnitOfWork]
    draft_generator: DraftScriptGenerator
    source_loader: GenerationSourceLoader
    clock: Clock = lambda: dt.datetime.now(dt.UTC)
    source_limits: GenerationSourceLimits = dc.field(
        default_factory=GenerationSourceLimits
    )
    metrics: ValueMetricsPort = dc.field(default_factory=NoopValueMetrics)
    monotonic_clock: MonotonicClockPort = dc.field(default_factory=PerfCounterClock)
    draft_id_factory_factory: DraftIdFactoryFactory = SequentialDraftIds
    lease: LeaseSettings = dc.field(default_factory=LeaseSettings)
    reconcile_timeout_seconds: float = DEFAULT_RECONCILE_TIMEOUT_SECONDS

"""Runtime collaborators consulted by generation-run persistence components.

`PersistenceRuntime` is the live property-based view the launcher supplies so
each persistence write reads the collaborator in force when it reaches that
write. `PersistenceContext` is the value-backed implementation tests construct
directly. Keeping them here leaves the `GenerationRunPersistence` component
inside the module-size limit and gives the failure component a narrow import.
"""

import dataclasses as dc
import typing as typ

from episodic.observability import NoopValueMetrics, ValueMetricsPort

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.generation.launcher_support import Clock, CostRecorderFactory


class PersistenceRuntime(typ.Protocol):
    """Live persistence-stage collaborators consulted at their use sites.

    Properties rather than values keep the component's reads aligned with the
    pre-split launcher, which read each field when it reached that write.
    """

    @property
    def uow_factory(self) -> cabc.Callable[[], CanonicalUnitOfWork]:
        """Factory for the detached units of work used by each write."""

    @property
    def clock(self) -> Clock:
        """Clock for event timestamps and terminal transitions."""

    @property
    def cost_recorder_factory(self) -> CostRecorderFactory | None:
        """Factory that binds a cost recorder to a unit of work."""

    @property
    def provider_name(self) -> str:
        """Provider name recorded in pinned pricing and provider-call costs."""

    @property
    def provider_operation(self) -> str:
        """Provider operation recorded in pinned pricing and provider-call costs."""

    @property
    def metrics(self) -> ValueMetricsPort:
        """Sink for terminal-state and draft-error metrics."""


@dc.dataclass(frozen=True, slots=True)
class PersistenceContext:
    """Value-backed persistence runtime for direct construction and tests.

    Attributes
    ----------
    uow_factory : cabc.Callable[[], CanonicalUnitOfWork]
        Factory for the detached units of work used by each write.
    clock : Clock
        Clock for event timestamps and terminal transitions.
    cost_recorder_factory : CostRecorderFactory | None
        Factory that binds a cost recorder to a unit of work, or ``None`` to
        disable cost recording.
    provider_name : str
        Provider name recorded in pinned pricing and provider-call costs.
    provider_operation : str
        Provider operation recorded in pinned pricing and provider-call costs.
    metrics : ValueMetricsPort
        Sink for terminal-state and draft-error metrics.
    """

    uow_factory: cabc.Callable[[], CanonicalUnitOfWork]
    clock: Clock
    cost_recorder_factory: CostRecorderFactory | None = None
    provider_name: str = "openai"
    provider_operation: str = "chat_completions"
    metrics: ValueMetricsPort = dc.field(default_factory=NoopValueMetrics)


__all__ = ["PersistenceContext", "PersistenceRuntime"]

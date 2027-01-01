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
    import uuid

    from episodic.canonical.generation_quality import QualityMode
    from episodic.canonical.generation_usage_spool_ports import GenerationUsageSpoolPort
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

    @property
    def usage_spool(self) -> GenerationUsageSpoolPort | None:
        """Durable spool storing a retained draft's usage for recovery."""

    async def claim_token_for(self, run_id: uuid.UUID) -> uuid.UUID | None:
        """Return the stored claim proof owning a run, if any."""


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
    usage_spool : GenerationUsageSpoolPort | None
        Durable spool storing a retained draft's usage for recovery.
    """

    uow_factory: cabc.Callable[[], CanonicalUnitOfWork]
    clock: Clock
    cost_recorder_factory: CostRecorderFactory | None = None
    provider_name: str = "openai"
    provider_operation: str = "chat_completions"
    metrics: ValueMetricsPort = dc.field(default_factory=NoopValueMetrics)
    usage_spool: GenerationUsageSpoolPort | None = None

    async def claim_token_for(self, run_id: uuid.UUID) -> uuid.UUID | None:
        """Return the stored claim proof owning a run, if any."""
        return await read_claim_token(self.uow_factory, run_id)


async def read_claim_token(
    uow_factory: cabc.Callable[[], CanonicalUnitOfWork],
    run_id: uuid.UUID,
) -> uuid.UUID | None:
    """Read a run's claim proof in a unit of work of its own."""
    async with uow_factory() as uow:
        return await uow.generation_runs.claim_token_for(run_id)


async def read_quality_mode(
    uow_factory: cabc.Callable[[], CanonicalUnitOfWork],
    run_id: uuid.UUID,
) -> QualityMode | None:
    """Read a run's requested quality mode before the graph forks on it."""
    async with uow_factory() as uow:
        run = await uow.generation_runs.get_run(run_id)
    return None if run is None else run.quality_mode


async def replay_transaction_usage(
    uow: CanonicalUnitOfWork,
    run_id: uuid.UUID,
) -> int:
    """Replay suspended spooled usage inside *uow*'s open transaction.

    The composite run port declares the replay capability, so the call goes
    through the typed protocol. The locked terminal transition in the same
    transaction admits no later spool save; an adapter without a durable spool
    implements the capability explicitly and reports zero rows.

    Returns
    -------
    int
        The number of suspended spool rows replayed or retired.
    """
    return await uow.generation_runs.replay_suspended_usage(run_id)


__all__ = [
    "PersistenceContext",
    "PersistenceRuntime",
    "read_claim_token",
    "read_quality_mode",
    "replay_transaction_usage",
]

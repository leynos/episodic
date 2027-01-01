"""Value objects and port for recording workflow-run costs.

`CostRecorderPort` is the application boundary orchestration and generation
code use to pin pricing, record provider calls, and write a run roll-up. The
request value objects and the Protocol live here, separate from the
`CostRecorder` coordinator, so the coordinator stays inside the module-size
limit and callers can type against the port without importing the concrete
recorder.
"""

import dataclasses as dc
import typing as typ

from episodic.cost._time import require_aware
from episodic.cost.ports import (
    BillingPeriodKey,
    CostLedgerEntryId,
    IdempotencyKey,
    PricingModel,
    UsageSource,
    require_priced_service,
)
from episodic.cost.pricing_snapshot import (
    PricedService,
    PricingSnapshot,
    PricingSubject,
    pricing_subject_of,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt

_RECORDED_AT_TIMEZONE_ERROR = (
    "provider call recorded_at must include timezone information."
)


@dc.dataclass(frozen=True, slots=True)
class ProviderCallRecord:
    """Application request to record one provider call.

    ``selected_snapshot`` carries the immutable snapshot captured for this
    call, such as a draft event's embedded snapshot. When present it is
    authoritative for pricing this call, even if the run already holds a
    run-level pin for the same provider operation and billing month.
    """

    idempotency_key: IdempotencyKey
    parent_cost_entry_id: CostLedgerEntryId | None
    provider_type: PricedService
    provider_name: str
    model: str
    workflow_node: str
    operation: str
    usage: cabc.Mapping[str, int]
    usage_source: UsageSource
    usage_complete: bool
    pricing_model: PricingModel
    retry_attempt: int
    billing_period_key: BillingPeriodKey
    workflow_run_id: str
    recorded_at: dt.datetime
    selected_snapshot: PricingSnapshot | None = None

    def __post_init__(self) -> None:
        """Require a priced service and an unambiguous instant before pricing."""
        require_priced_service(self.provider_type)
        require_aware(
            self.recorded_at,
            field="recorded_at",
            error_message=_RECORDED_AT_TIMEZONE_ERROR,
        )
        if (
            self.selected_snapshot is not None
            and self.selected_snapshot.subject != self.subject
        ):
            msg = (
                f"selected snapshot prices {self.selected_snapshot.subject!r}, "
                f"not {self.subject!r}."
            )
            raise ValueError(msg)

    @property
    def subject(self) -> PricingSubject:
        """The priced subject this call requests."""
        return PricingSubject(
            service_kind=self.provider_type,
            provider_name=self.provider_name,
            model=self.model,
            operation=self.operation,
        )


@dc.dataclass(frozen=True, slots=True)
class CostProviderOperation:
    """Provider operation whose pricing should be pinned for a run.

    ``selected_snapshot`` carries a snapshot resolved earlier and embedded in
    durable state. When present, ``pin_run_pricing`` pins that snapshot
    directly instead of resolving the catalogue again, so a crash, card edit,
    or card removal after selection cannot change the pinned price.
    """

    service_kind: PricedService
    provider_name: str
    model: str
    operation: str
    selected_snapshot: PricingSnapshot | None = None

    def __post_init__(self) -> None:
        """Reject a selected snapshot that prices another subject."""
        if (
            self.selected_snapshot is not None
            and self.selected_snapshot.subject != self.subject
        ):
            msg = (
                f"selected snapshot prices {self.selected_snapshot.subject!r}, "
                f"not {self.subject!r}."
            )
            raise ValueError(msg)

    @property
    def subject(self) -> PricingSubject:
        """The priced subject this operation pins."""
        return pricing_subject_of(self)


@dc.dataclass(frozen=True, slots=True)
class ResolvedProviderPricing:
    """Provider operation paired with the immutable snapshot selected for it.

    Keeping the pair together makes it impossible to pass a snapshot chosen
    for one subject to a pin for another, and lets callers cache the selection
    on an operation's identity before a pin failure or process stop.

    Attributes
    ----------
    operation : CostProviderOperation
        Provider operation the snapshot prices; carries no snapshot of its own.
    snapshot : PricingSnapshot
        Immutable snapshot selected at the captured call instant.
    """

    operation: CostProviderOperation
    snapshot: PricingSnapshot

    def __post_init__(self) -> None:
        """Reject a pair whose snapshot prices a different subject."""
        if self.operation.selected_snapshot is not None:
            msg = "resolved operation must not already carry a selected snapshot."
            raise ValueError(msg)
        if self.snapshot.subject != self.operation.subject:
            msg = (
                f"resolved snapshot prices {self.snapshot.subject!r}, "
                f"not {self.operation.subject!r}."
            )
            raise ValueError(msg)

    @property
    def pinned_operation(self) -> CostProviderOperation:
        """Operation carrying *snapshot* for direct pinning."""
        return dc.replace(self.operation, selected_snapshot=self.snapshot)


@typ.runtime_checkable
class PricingSnapshotResolver(typ.Protocol):  # pragma: no mutate block
    """Recorder capability that selects and pins immutable snapshots.

    A recorder implementing this protocol lets callers select the immutable
    snapshot before its pin transaction and embed it in durable event state,
    so a crash, card edit, or card removal in between cannot change the price.
    """

    async def resolve_pricing_snapshot(
        self,
        provider: CostProviderOperation,
        *,
        at: dt.datetime | None = None,
    ) -> ResolvedProviderPricing:
        """Select the pricing snapshot a provider operation will pin."""
        raise NotImplementedError


@typ.runtime_checkable
class CostRecorderPort(typ.Protocol):  # pragma: no mutate block
    """Application port for recording the costs of one workflow run."""

    async def pin_run_pricing(
        self,
        workflow_run_id: str,
        providers: tuple[CostProviderOperation, ...],
        billing_period_key: BillingPeriodKey,
        *,
        at: dt.datetime | None = None,
    ) -> None:
        """Pin pricing snapshots before recording provider calls.

        ``at`` is the captured call instant used to select each card; ``None``
        resolves at the current time for a run pinned before its calls. A
        provider carrying ``selected_snapshot`` pins that snapshot directly.
        """
        raise NotImplementedError

    async def record_provider_call(
        self,
        record: ProviderCallRecord,
    ) -> CostLedgerEntryId:
        """Record one priced provider call and return its ledger entry id."""
        raise NotImplementedError

    async def finalize_run(
        self,
        workflow_run_id: str,
        workflow_node: str | None,
        *,
        recorded_at: dt.datetime | None = None,
    ) -> CostLedgerEntryId:
        """Write the final run roll-up and return its ledger entry id.

        ``recorded_at`` is the captured call instant used for the roll-up
        timestamp and billing period; ``None`` uses the current time.
        """
        raise NotImplementedError


__all__ = [
    "CostProviderOperation",
    "CostRecorderPort",
    "PricingSnapshotResolver",
    "ProviderCallRecord",
    "ResolvedProviderPricing",
]

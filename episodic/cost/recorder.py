"""Application coordinator for cost recording.

`CostRecorder` composes a pricing catalogue, the pure `PricingEngine`, a
snapshot repository, and a ledger port. Orchestration code submits a
`ProviderCallRecord`; the recorder resolves the pricing snapshot, computes a
`PricedCall`, builds the ledger entry, and delegates persistence to
`CostLedgerPort`. Pinned runs are priced from the persisted snapshot, so edits
to the source rate card never reprice recorded history.

```python
recorder = CostRecorder(ledger, snapshots, catalogue, PricingEngine())
entry_id = await recorder.record_provider_call(record)
```
"""

import dataclasses as dc
import datetime as dt
import typing as typ

from episodic.cost._time import require_aware
from episodic.cost.engine import PricingRequest
from episodic.cost.ports import (
    BillingPeriodKey,
    CostLedgerEntryId,
    CostLedgerPort,
    CurrencyCode,
    IdempotencyKey,
    LedgerScope,
    PricedCall,
    PricingCataloguePort,
    ProviderCallLedgerEntry,
    RunPricingKey,
    TaskRollupLedgerEntry,
    UsageSource,
)
from episodic.cost.pricing_snapshot_ports import PricingSnapshotIntegrityError
from episodic.cost.primitives import billing_period_key_for
from episodic.cost.recorder_types import (
    CostProviderOperation,
    CostRecorderPort,
    ProviderCallRecord,
    ResolvedProviderPricing,
)
from episodic.logging import get_logger, log_warning

_log = get_logger(__name__)


def _run_pricing_key(
    workflow_run_id: str,
    provider: CostProviderOperation,
    billing_period_key: BillingPeriodKey,
) -> RunPricingKey:
    """Build the ledger key identifying one provider operation's run pin."""
    return RunPricingKey(
        workflow_run_id=workflow_run_id,
        provider_name=provider.provider_name,
        model=provider.model,
        operation=provider.operation,
        billing_period_key=billing_period_key,
    )


if typ.TYPE_CHECKING:
    from episodic.cost.engine import PricingEngine
    from episodic.cost.pricing_snapshot import (
        PricingSnapshot,
        PricingSubject,
    )
    from episodic.cost.pricing_snapshot_ports import PricingSnapshotRepository
    from episodic.cost.primitives import PricingSnapshotId


@dc.dataclass(frozen=True, slots=True)
class CostRecorder:
    """Coordinate pricing and ledger writes for orchestration code."""

    ledger: CostLedgerPort
    snapshots: PricingSnapshotRepository
    pricing_catalogue: PricingCataloguePort
    pricing_engine: PricingEngine

    async def _resolve_pricing_snapshot(
        self,
        subject: PricingSubject,
        *,
        at: dt.datetime | None = None,
    ) -> PricingSnapshot:
        """Resolve the pricing snapshot effective for *subject* at *at*."""
        return await self.pricing_catalogue.resolve(subject, at=at)

    async def resolve_pricing_snapshot(
        self,
        provider: CostProviderOperation,
        *,
        at: dt.datetime | None = None,
    ) -> ResolvedProviderPricing:
        """Select and return the immutable snapshot *provider* pins at *at*.

        Parameters
        ----------
        provider : CostProviderOperation
            Provider operation whose pricing card should be selected.
        at : datetime.datetime | None, optional
            Captured call instant used to select the card; ``None`` resolves
            at the current time.

        Returns
        -------
        ResolvedProviderPricing
            The operation paired with the snapshot a pin for it at *at* would
            persist.
        """
        if at is not None:
            require_aware(at, field="at")
        snapshot = (
            provider.selected_snapshot
            if provider.selected_snapshot is not None
            else await self._resolve_pricing_snapshot(provider.subject, at=at)
        )
        return ResolvedProviderPricing(
            operation=dc.replace(provider, selected_snapshot=None),
            snapshot=snapshot,
        )

    async def pin_run_pricing(
        self,
        workflow_run_id: str,
        providers: tuple[CostProviderOperation, ...],
        billing_period_key: BillingPeriodKey,
        *,
        at: dt.datetime | None = None,
    ) -> None:
        """Resolve and persist pricing pins for one workflow run.

        A provider carrying ``selected_snapshot`` pins that immutable snapshot
        directly rather than resolving the catalogue, so a snapshot embedded in
        durable state keeps its price after a card edit or removal.

        Raises
        ------
        LookupError
            If the catalogue cannot resolve a pricing snapshot.
        CostAccountingError
            If pricing or ledger validation fails.
        """  # ruff: ignore[extraneous-docstring-exception]  # Collaborating ports propagate these domain exceptions.
        if at is not None:
            require_aware(at, field="at")
        pinned_at = dt.datetime.now(dt.UTC)
        for provider in providers:
            key = _run_pricing_key(workflow_run_id, provider, billing_period_key)
            existing_pin = await self.ledger.get_run_pricing_pin(key)
            if existing_pin is not None:
                continue
            snapshot = (
                provider.selected_snapshot
                if provider.selected_snapshot is not None
                else await self._resolve_pricing_snapshot(provider.subject, at=at)
            )
            ensured = await self.snapshots.ensure(snapshot)
            await self.ledger.pin_run_pricing(
                key,
                ensured.pricing_snapshot_id,
                pinned_at,
            )

    @staticmethod
    def _build_provider_call_entry(
        record: ProviderCallRecord,
        pricing_snapshot_id: PricingSnapshotId,
        priced_call: PricedCall,
    ) -> ProviderCallLedgerEntry:
        """Construct a provider-call ledger entry from priced call data."""
        return ProviderCallLedgerEntry(
            idempotency_key=record.idempotency_key,
            parent_cost_entry_id=record.parent_cost_entry_id,
            scope=LedgerScope.PROVIDER_CALL,
            provider_type=record.provider_type,
            provider_name=record.provider_name,
            workflow_node=record.workflow_node,
            operation=record.operation,
            pricing_snapshot_id=pricing_snapshot_id,
            usage=record.usage,
            usage_source=record.usage_source,
            usage_complete=record.usage_complete,
            computed_cost_minor=priced_call.computed_cost_minor,
            currency=priced_call.currency,
            pricing_model=record.pricing_model,
            retry_attempt=record.retry_attempt,
            billing_period_key=record.billing_period_key,
            workflow_run_id=record.workflow_run_id,
            recorded_at=record.recorded_at,
        )

    @staticmethod
    def _record_subject(record: ProviderCallRecord) -> PricingSubject:
        """Return the priced subject a provider-call record describes."""
        return record.subject

    async def _read_pinned_snapshot(
        self, record: ProviderCallRecord
    ) -> tuple[PricingSnapshot, PricingSnapshotId] | None:
        """Read the run's pinned snapshot and identifier, or None when unpinned.

        Returns
        -------
        tuple[PricingSnapshot, PricingSnapshotId] or None
            The pinned snapshot and its stored identifier, or None when the run
            has no pin and the call must resolve and persist one.

        Raises
        ------
        PricingSnapshotIntegrityError
            If the pinned snapshot prices a different subject than the call.
        """
        key = RunPricingKey(
            workflow_run_id=record.workflow_run_id,
            provider_name=record.provider_name,
            model=record.model,
            operation=record.operation,
            billing_period_key=record.billing_period_key,
        )
        pinned_snapshot_id = await self.ledger.get_run_pricing_pin(key)
        if pinned_snapshot_id is None:
            return None
        pinned = await self.snapshots.get(pinned_snapshot_id)
        subject = self._record_subject(record)
        if pinned.subject == subject:
            return pinned, pinned_snapshot_id
        # The pin key omits the service kind, so two service kinds that share
        # every other field would collide. Refuse rather than price this call
        # with another service's rates.
        msg = (
            f"pinned pricing snapshot {pinned_snapshot_id} prices "
            f"{pinned.subject!r}, not {subject!r}."
        )
        # The refusal is the only signal that a run pinned the wrong snapshot
        # kind; without it the failure looks like any other integrity error in
        # the logs.
        log_warning(
            _log,
            "pricing_snapshot_pin_refused run=%s snapshot=%s pinned=%r requested=%r",
            record.workflow_run_id,
            pinned_snapshot_id,
            pinned.subject,
            subject,
        )
        raise PricingSnapshotIntegrityError(msg)

    async def _persist_snapshot(self, snapshot: PricingSnapshot) -> PricingSnapshotId:
        """Persist *snapshot* and return the identifier the store assigned."""
        ensured = await self.snapshots.ensure(snapshot)
        return ensured.pricing_snapshot_id

    async def _call_snapshot(
        self,
        record: ProviderCallRecord,
    ) -> tuple[PricingSnapshot, PricingSnapshotId]:
        """Select the snapshot and identifier that price *record*.

        A call carrying its own captured snapshot is priced from it: two drafts
        in one billing month across a card change keep their separate captured
        prices even though the run pin holds only the first one. A call without
        a captured snapshot reuses the run's pin, or resolves at its captured
        instant when the run has no pin and persists the result first.

        Returns
        -------
        tuple[PricingSnapshot, PricingSnapshotId]
            The snapshot the call is priced from and its stored identifier.
        """
        selected = record.selected_snapshot
        if selected is not None:
            return selected, await self._persist_snapshot(selected)
        pinned = await self._read_pinned_snapshot(record)
        if pinned is not None:
            return pinned
        # Resolve at the instant the call was captured, not at wall-clock now:
        # a card that became effective in between must not reprice it.
        snapshot = await self._resolve_pricing_snapshot(
            self._record_subject(record),
            at=record.recorded_at,
        )
        # An unpinned call must persist the snapshot before the ledger row
        # references it; a pin's foreign key already guarantees its row.
        pricing_snapshot_id = await self._persist_snapshot(snapshot)
        return snapshot, pricing_snapshot_id

    async def record_provider_call(
        self,
        record: ProviderCallRecord,
    ) -> CostLedgerEntryId:
        """Price and record a provider-call ledger entry.

        Parameters
        ----------
        record : ProviderCallRecord
            Provider-call details collected by orchestration.

        Returns
        -------
        CostLedgerEntryId
            Identifier returned by the ledger port.

        Raises
        ------
        LookupError
            If the catalogue cannot resolve a pricing snapshot.
        CostAccountingError
            If pricing or ledger validation fails.
        """  # ruff: ignore[extraneous-docstring-exception]  # Collaborating ports propagate these domain exceptions.
        snapshot, pricing_snapshot_id = await self._call_snapshot(record)
        priced_call = self.pricing_engine.price(
            snapshot,
            PricingRequest(
                usage=record.usage,
                operation=record.operation,
                is_estimated=record.usage_source is UsageSource.ESTIMATED,
            ),
        )
        entry = self._build_provider_call_entry(
            record,
            pricing_snapshot_id,
            priced_call,
        )
        return await self.ledger.record_call(entry)

    async def finalize_run(
        self,
        workflow_run_id: str,
        workflow_node: str | None,
        *,
        recorded_at: dt.datetime | None = None,
    ) -> CostLedgerEntryId:
        """Record the final run roll-up from persisted provider-call costs."""
        instant = dt.datetime.now(dt.UTC) if recorded_at is None else recorded_at
        require_aware(instant, field="recorded_at")
        total_cost_minor = await self.ledger.sum_provider_call_costs(workflow_run_id)
        rollup = TaskRollupLedgerEntry(
            idempotency_key=IdempotencyKey(f"run:{workflow_run_id}:rollup"),
            workflow_run_id=workflow_run_id,
            workflow_node=workflow_node,
            computed_cost_minor=total_cost_minor,
            currency=CurrencyCode("USD"),
            billing_period_key=billing_period_key_for(instant),
            recorded_at=instant,
        )
        return await self.record_task_rollup(rollup)

    async def record_task_rollup(
        self,
        rollup: TaskRollupLedgerEntry,
    ) -> CostLedgerEntryId:
        """Record a final task or run-level roll-up.

        Parameters
        ----------
        rollup : TaskRollupLedgerEntry
            Roll-up entry computed at task or run completion.

        Returns
        -------
        CostLedgerEntryId
            Identifier returned by the ledger port.

        Notes
        -----
        The recorder delegates idempotency and persistence to
        `ledger.record_task_rollup`.
        """
        return await self.ledger.record_task_rollup(rollup)


__all__ = [
    "CostProviderOperation",
    "CostRecorder",
    "CostRecorderPort",
    "ProviderCallRecord",
    "ResolvedProviderPricing",
]

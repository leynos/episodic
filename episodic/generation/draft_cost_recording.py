"""Record provider-call and roll-up costs for one generated draft.

The launcher and the lease-reclamation sweep both cost a draft when they end a
run. Sharing this operation keeps the pinned pricing, provider-call record, and
run roll-up identical on every terminal path. The pricing pin is created
immediately after the draft event commits, in its own transaction, so the
immutable snapshot survives later rate-card edits or removals before a delayed
termination or reclamation without risking the committed draft event on a pin
failure. Terminal-transaction reconciliation of committed events and an
uncommitted in-memory draft lives in
:mod:`episodic.generation.draft_cost_reconciliation`.
"""

import collections.abc as cabc  # ruff: ignore[typing-only-standard-library-import] - annotations are evaluated at runtime.
import dataclasses as dc
import typing as typ

from episodic.cost.ports import (
    BillingPeriodKey,
    IdempotencyKey,
    PricingModel,
    UsageSource,
)
from episodic.cost.pricing_snapshot import (
    PricedService,
    PricingSnapshot,
)
from episodic.cost.primitives import billing_period_key_for
from episodic.cost.recorder import (
    CostProviderOperation,
    ProviderCallRecord,
)
from episodic.generation.draft_cost_payload import parse_draft_cost_payload
from episodic.llm import (  # ruff: ignore[typing-only-first-party-import] - annotations are evaluated at runtime.
    LLMUsage,
    ProviderCallUsage,
)

if typ.TYPE_CHECKING:
    import datetime as dt
    import uuid

    from episodic.cost.recorder import CostRecorderPort
    from episodic.generation.draft_script import DraftScriptResult


@dc.dataclass(frozen=True, slots=True)
class DraftCostRecord:
    """Provider-call facts needed to cost one generated draft.

    ``recorded_at`` is the captured call or event instant used for pricing,
    billing, and ledger timestamps, not the terminal transition's sweep
    instant. ``provider_call_usage`` carries provider usage details when
    supplied. ``pricing_snapshot`` is the immutable snapshot embedded when the
    draft event committed, when available; a present snapshot pins its own
    price without resolving the current catalogue.
    """

    run_id: uuid.UUID
    model: str
    usage: LLMUsage
    provider_name: str
    provider_operation: str
    provider_response_id: str
    recorded_at: dt.datetime
    provider_call_usage: ProviderCallUsage | None = None
    pricing_snapshot: PricingSnapshot | None = None


def draft_captured_instant(
    provider_call_usage: ProviderCallUsage | None,
    *,
    fallback: dt.datetime,
) -> dt.datetime:
    """Return the captured call start instant, or *fallback* when absent."""
    if provider_call_usage is not None and provider_call_usage.started_at is not None:
        return provider_call_usage.started_at
    return fallback


def draft_cost_record_for_result(
    run_id: uuid.UUID,
    result: DraftScriptResult,
    *,
    provider: tuple[str, str],
    fallback: dt.datetime,
) -> DraftCostRecord:
    """Build one draft cost record from an in-memory draft result.

    Parameters
    ----------
    run_id : uuid.UUID
        Generation run that produced the draft.
    result : DraftScriptResult
        Generated draft with provider usage and metadata.
    provider : tuple[str, str]
        Provider name and operation that served the draft call.
    fallback : datetime.datetime
        Captured event instant used when the provider recorded no call start.

    Returns
    -------
    DraftCostRecord
        Cost facts ready for pinning or terminal recording.
    """
    provider_name, provider_operation = provider
    return DraftCostRecord(
        run_id=run_id,
        model=result.model,
        usage=result.usage,
        provider_name=provider_name,
        provider_operation=provider_operation,
        provider_response_id=result.provider_response_id,
        recorded_at=draft_captured_instant(
            result.provider_call_usage,
            fallback=fallback,
        ),
        provider_call_usage=result.provider_call_usage,
    )


def draft_provider_operation(record: DraftCostRecord) -> CostProviderOperation:
    """Build the provider operation a draft cost record pins.

    Parameters
    ----------
    record : DraftCostRecord
        Draft cost facts whose model, provider, and operation identify the
        pricing subject and, when present, carry the embedded snapshot.

    Returns
    -------
    CostProviderOperation
        Provider operation carrying any embedded snapshot so pinning reuses it.
    """
    return CostProviderOperation(
        service_kind=PricedService.LLM,
        provider_name=record.provider_name,
        model=record.model,
        operation=record.provider_operation,
        selected_snapshot=record.pricing_snapshot,
    )


async def pin_draft_pricing(
    recorder: CostRecorderPort,
    record: DraftCostRecord,
) -> BillingPeriodKey:
    """Pin the pricing snapshot for one draft at its captured instant.

    Parameters
    ----------
    recorder : CostRecorderPort
        Cost recorder bound to the transaction pinning the draft's pricing or
        ending the run.
    record : DraftCostRecord
        Draft cost facts whose model, provider, operation, and recorded instant
        select and pin the pricing snapshot. When the record carries an
        embedded snapshot, that snapshot is pinned without resolving the
        catalogue again.

    Returns
    -------
    BillingPeriodKey
        UTC billing month key derived from ``record.recorded_at``.
    """
    billing_period_key = billing_period_key_for(record.recorded_at)
    await recorder.pin_run_pricing(
        str(record.run_id),
        (draft_provider_operation(record),),
        billing_period_key,
        at=record.recorded_at,
    )
    return billing_period_key


async def record_draft_cost(
    recorder: CostRecorderPort,
    record: DraftCostRecord,
) -> None:
    """Pin pricing and record the provider call for one generated draft.

    A run may end with more than one recorded draft. The caller records every
    draft first and then finalizes the run's roll-up once, because the ledger
    keeps the first roll-up written under a run's idempotency key.

    Parameters
    ----------
    recorder : CostRecorderPort
        Cost recorder bound to the transaction that ends the run.
    record : DraftCostRecord
        Draft cost facts to persist. Its ``recorded_at`` instant picks the
        effective pricing card and billing period and is written to the ledger.
    """
    billing_period_key = await pin_draft_pricing(recorder, record)
    usage = record.provider_call_usage
    usage_metrics = (
        dict(usage.usage_metrics)
        if usage is not None
        else {
            "input_tokens": record.usage.input_tokens,
            "output_tokens": record.usage.output_tokens,
        }
    )
    await recorder.record_provider_call(
        ProviderCallRecord(
            idempotency_key=IdempotencyKey(
                f"run:{record.run_id}:node:draft:call:"
                f"{record.provider_response_id}:attempt:0"
            ),
            parent_cost_entry_id=None,
            provider_type=PricedService.LLM,
            provider_name=record.provider_name,
            model=record.model,
            workflow_node="draft",
            operation=record.provider_operation,
            usage=usage_metrics,
            usage_source=(
                usage.usage_source if usage is not None else UsageSource.PROVIDER
            ),
            usage_complete=usage.usage_complete if usage is not None else True,
            pricing_model=PricingModel.PAYG,
            retry_attempt=0,
            billing_period_key=billing_period_key,
            workflow_run_id=str(record.run_id),
            recorded_at=record.recorded_at,
            selected_snapshot=record.pricing_snapshot,
        )
    )


async def finalize_run_rollup(
    recorder: CostRecorderPort,
    run_id: uuid.UUID,
    records: cabc.Sequence[DraftCostRecord],
) -> None:
    """Finalize a run's roll-up once from all of its recorded drafts.

    The ledger keeps the first roll-up written under a run's idempotency key,
    so the caller finalizes only after every draft is recorded and never
    finalizes a run with no drafted cost. The roll-up's capture instant and
    billing month come from the latest draft's captured instant, so the total
    covers every draft and matches the most recent billing period.

    Parameters
    ----------
    recorder : CostRecorderPort
        Cost recorder bound to the transaction that ends the run.
    run_id : uuid.UUID
        Generation run whose roll-up is finalized.
    records : collections.abc.Sequence[DraftCostRecord]
        Draft cost records already recorded for *run_id*.

    Raises
    ------
    ValueError
        If *records* is empty, because that run has no roll-up to write.
    """
    if not records:
        msg = f"run {run_id} has no recorded draft cost to finalize."
        raise ValueError(msg)
    captured = max(record.recorded_at for record in records)
    await recorder.finalize_run(str(run_id), "draft", recorded_at=captured)


def draft_cost_from_event(
    run_id: uuid.UUID,
    payload: cabc.Mapping[str, object],
    *,
    event_occurred_at: dt.datetime,
) -> DraftCostRecord | None:
    """Build a draft cost record from a ``draft.generated`` event payload.

    Events written before ``EP-M1`` lack the provider fields, and any malformed
    event is returned as ``None`` so the sweep can count it as an unledgered
    draft rather than guess a price.

    Parameters
    ----------
    run_id : uuid.UUID
        Generation run whose event carries the draft facts.
    payload : collections.abc.Mapping[str, object]
        Decoded ``draft.generated`` event payload.
    event_occurred_at : dt.datetime
        Captured event instant, used for pricing when the provider did not
        capture a call start.

    Returns
    -------
    DraftCostRecord | None
        The cost facts, or ``None`` when the payload lacks required fields.
    """
    parsed = parse_draft_cost_payload(payload)
    if parsed is None:
        return None
    return DraftCostRecord(
        run_id=run_id,
        model=parsed.model,
        usage=parsed.usage,
        provider_name=parsed.provider_name,
        provider_operation=parsed.provider_operation,
        provider_response_id=parsed.provider_response_id,
        recorded_at=draft_captured_instant(
            parsed.provider_call_usage,
            fallback=event_occurred_at,
        ),
        provider_call_usage=parsed.provider_call_usage,
        pricing_snapshot=parsed.pricing_snapshot,
    )


__all__ = [
    "DraftCostRecord",
    "draft_captured_instant",
    "draft_cost_from_event",
    "draft_cost_record_for_result",
    "draft_provider_operation",
    "finalize_run_rollup",
    "pin_draft_pricing",
    "record_draft_cost",
]

"""Record provider-call and roll-up costs for one generated draft.

The launcher and the lease-reclamation sweep both cost a draft when they end a
run. Sharing this operation keeps the pinned pricing, provider-call record, and
run roll-up identical on every terminal path.
"""

import dataclasses as dc
import typing as typ

from episodic.cost.ports import (
    BillingPeriodKey,
    IdempotencyKey,
    PricingModel,
    UsageSource,
)
from episodic.cost.pricing_snapshot import PricedService
from episodic.cost.recorder import (
    CostProviderOperation,
    ProviderCallRecord,
)

if typ.TYPE_CHECKING:
    import datetime as dt
    import uuid

    from episodic.cost.recorder import CostRecorderPort
    from episodic.llm import LLMUsage, ProviderCallUsage


@dc.dataclass(frozen=True, slots=True)
class DraftCostRecord:
    """Provider-call facts needed to cost one generated draft.

    Attributes
    ----------
    run_id : uuid.UUID
        Generation run whose cost ledger receives the entries.
    model : str
        Provider model identifier used for the draft.
    usage : LLMUsage
        Normalized token usage returned by the provider.
    provider_name : str
        Provider name recorded in the pricing pin and provider-call entry.
    provider_operation : str
        Provider operation recorded in the pricing pin and provider-call entry.
    provider_response_id : str
        Provider response identifier used in the idempotency key.
    recorded_at : dt.datetime
        Timezone-aware instant written to the provider-call entry.
    provider_call_usage : ProviderCallUsage | None
        Provider-specific usage details, when the provider supplied them.
    """

    run_id: uuid.UUID
    model: str
    usage: LLMUsage
    provider_name: str
    provider_operation: str
    provider_response_id: str
    recorded_at: dt.datetime
    provider_call_usage: ProviderCallUsage | None = None


async def record_draft_cost(
    recorder: CostRecorderPort,
    record: DraftCostRecord,
) -> None:
    """Pin pricing and record the provider call and draft roll-up for a run.

    Parameters
    ----------
    recorder : CostRecorderPort
        Cost recorder bound to the transaction that ends the run.
    record : DraftCostRecord
        Draft cost facts to persist.
    """
    billing_period_key = BillingPeriodKey(record.recorded_at.strftime("%Y-%m"))
    await recorder.pin_run_pricing(
        str(record.run_id),
        (
            CostProviderOperation(
                service_kind=PricedService.LLM,
                provider_name=record.provider_name,
                model=record.model,
                operation=record.provider_operation,
            ),
        ),
        billing_period_key,
    )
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
            provider_type="llm",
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
            recorded_at=record.recorded_at.isoformat(),
        )
    )
    await recorder.finalize_run(str(record.run_id), "draft")


__all__ = [
    "DraftCostRecord",
    "record_draft_cost",
]

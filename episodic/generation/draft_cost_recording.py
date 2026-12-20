"""Record provider-call and roll-up costs for one generated draft.

The launcher and the lease-reclamation sweep both cost a draft when they end a
run. Sharing this operation keeps the pinned pricing, provider-call record, and
run roll-up identical on every terminal path.
"""

import collections.abc as cabc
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
from episodic.llm import LLMUsage

if typ.TYPE_CHECKING:
    import datetime as dt
    import uuid

    from episodic.cost.recorder import CostRecorderPort
    from episodic.llm import ProviderCallUsage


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


def draft_cost_from_event(
    run_id: uuid.UUID,
    payload: cabc.Mapping[str, object],
    *,
    recorded_at: dt.datetime,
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
    recorded_at : dt.datetime
        Instant the reclaiming transaction records the cost at.

    Returns
    -------
    DraftCostRecord | None
        The cost facts, or ``None`` when the payload lacks required fields.
    """
    provider_name = _non_empty_string(payload.get("provider_name"))
    provider_operation = _non_empty_string(payload.get("provider_operation"))
    model = _non_empty_string(payload.get("model"))
    provider_response_id = _non_empty_string(payload.get("provider_response_id"))
    usage = _usage_from_payload(payload.get("usage"))
    if provider_name is None or provider_operation is None:
        return None
    if model is None or provider_response_id is None:
        return None
    if usage is None:
        return None
    return DraftCostRecord(
        run_id=run_id,
        model=model,
        usage=usage,
        provider_name=provider_name,
        provider_operation=provider_operation,
        provider_response_id=provider_response_id,
        recorded_at=recorded_at,
    )


def _non_empty_string(value: object) -> str | None:
    """Return a non-empty string value, or ``None``."""
    return value if isinstance(value, str) and value else None


def _integer(value: object) -> int | None:
    """Return an integer value, rejecting booleans, or ``None``."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _usage_from_payload(value: object) -> LLMUsage | None:
    """Decode normalized token usage from an event payload."""
    if not isinstance(value, cabc.Mapping):
        return None
    mapping = typ.cast("cabc.Mapping[str, object]", value)
    input_tokens = _integer(mapping.get("input_tokens"))
    output_tokens = _integer(mapping.get("output_tokens"))
    total_tokens = _integer(mapping.get("total_tokens"))
    if input_tokens is None or output_tokens is None:
        return None
    if total_tokens is None:
        return None
    return LLMUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
    )


__all__ = [
    "DraftCostRecord",
    "draft_cost_from_event",
    "record_draft_cost",
]

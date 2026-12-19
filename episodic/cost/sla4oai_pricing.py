"""Pricing rules for the research SLA4OAI dialect (decisions D4 and D5).

The only metric today's engine prices exactly per call is ``requests``. A plan
is accepted when every applicable quota is a single free cap with an overage
price that reduces to a whole number of minor units per request, and its
pricing and throughput terms add no charge of their own. Every refusal names
the plan, operation, metric, JSON pointer, and a deterministic reason.

Examples
--------
>>> rate = plan_rates(terms)["requests"]
>>> rate.unit
<UsageUnit.REQUEST: 'request'>
"""

import collections.abc as cabc
import decimal
import typing as typ

from episodic.cost.pricing_amounts import AmountRangeError, major_amount_rate
from episodic.cost.pricing_snapshot import (
    MeteredRate,
    PricingSnapshot,
    PricingSubject,
    SourceDocument,
    UsageUnit,
)
from episodic.cost.primitives import PricingSourceKind
from episodic.cost.sla4oai_document import Sla4OaiDocument, json_pointer
from episodic.cost.sla4oai_terms import (
    EffectivePlanTerms,
    PlanBinding,
    Sla4OaiPricingError,
    _at,
    _refuse,
    effective_plan_terms,
)

if typ.TYPE_CHECKING:
    import datetime as dt

__all__ = [
    "EffectivePlanTerms",
    "PlanBinding",
    "Sla4OaiPricingError",
    "effective_plan_terms",
    "plan_rates",
    "snapshot_from_plan",
]

_OPERATION_METRIC = "requests"


def _reject_other_metrics(terms: EffectivePlanTerms) -> None:
    """Refuse any quota metric other than ``requests`` on the bound operation."""
    binding = terms.binding
    for metric in sorted(terms.quotas):
        if metric == _OPERATION_METRIC or not terms.quotas[metric]:
            continue
        _refuse(
            binding,
            reason="unsupported_metric",
            metric=metric,
            pointer=terms.quota_pointers[metric],
            detail=f"quota metric {metric!r} cannot be priced by today's engine",
        )


def _reject_throughput_cost(terms: EffectivePlanTerms) -> None:
    """Refuse any throughput rate limit carrying a cost; ignore costless ones."""
    binding = terms.binding
    for metric in sorted(terms.rates):
        pointer = terms.rate_pointers[metric]
        for index, limit in enumerate(terms.rates[metric]):
            if limit.get("cost") is not None:
                _refuse(
                    binding,
                    reason="throughput_cost",
                    metric=metric,
                    pointer=_at(pointer, index, "cost"),
                    detail="throughput rate limits must not carry a cost",
                )


def _validate_limit_flags(
    binding: PlanBinding,
    limit: cabc.Mapping[str, object],
    limit_pointer: str,
) -> None:
    """Validate the optional ``custom`` flag and required zero ``max``."""
    custom = limit.get("custom")
    if custom is not None:
        if type(custom) is not bool:
            _refuse(
                binding,
                reason="limit_invalid",
                metric=_OPERATION_METRIC,
                pointer=_at(limit_pointer, "custom"),
                detail="limit.custom must be a boolean",
            )
        if custom:
            _refuse(
                binding,
                reason="limit_custom",
                metric=_OPERATION_METRIC,
                pointer=_at(limit_pointer, "custom"),
                detail="custom quota limits are not supported",
            )
    max_value = limit.get("max")
    if type(max_value) is not int or max_value != 0:
        _refuse(
            binding,
            reason="limit_max",
            metric=_OPERATION_METRIC,
            pointer=_at(limit_pointer, "max"),
            detail=(
                "included quota is not supported: requests quota max must be "
                "the integer 0"
            ),
        )


def _nested_overage_mapping(
    binding: PlanBinding,
    mapping: cabc.Mapping[str, object],
    key: str,
    pointer: str,
) -> cabc.Mapping[str, object]:
    """Return a required nested overage mapping or refuse its absence."""
    raw = mapping.get(key)
    if not isinstance(raw, cabc.Mapping):
        _refuse(
            binding,
            reason="missing_overage",
            metric=_OPERATION_METRIC,
            pointer=pointer,
            detail="requests limit must carry cost.overage",
        )
    return typ.cast("cabc.Mapping[str, object]", raw)


def _validate_overage_amount(
    binding: PlanBinding,
    amount: object,
    pointer: str,
) -> int | decimal.Decimal:
    """Validate that the overage cost is finite and non-negative."""
    if type(amount) is bool or not isinstance(amount, (int, decimal.Decimal)):
        _refuse(
            binding,
            reason="invalid_cost",
            metric=_OPERATION_METRIC,
            pointer=pointer,
            detail="cost.overage.cost must be a finite non-negative number",
        )
    if isinstance(amount, decimal.Decimal) and not amount.is_finite():
        _refuse(
            binding,
            reason="invalid_cost",
            metric=_OPERATION_METRIC,
            pointer=pointer,
            detail="cost.overage.cost must be finite",
        )
    if amount < 0:
        _refuse(
            binding,
            reason="invalid_cost",
            metric=_OPERATION_METRIC,
            pointer=pointer,
            detail="cost.overage.cost must be non-negative",
        )
    return amount


def _overage_price(
    binding: PlanBinding,
    limit: cabc.Mapping[str, object],
    limit_pointer: str,
) -> tuple[int | decimal.Decimal, int, str]:
    """Return the validated overage amount, count, and amount pointer."""
    cost = _nested_overage_mapping(
        binding,
        limit,
        "cost",
        _at(limit_pointer, "cost"),
    )
    overage = _nested_overage_mapping(
        binding,
        cost,
        "overage",
        _at(limit_pointer, "cost", "overage"),
    )
    count = overage.get("overage")
    if type(count) is not int or count <= 0:
        _refuse(
            binding,
            reason="invalid_overage",
            metric=_OPERATION_METRIC,
            pointer=_at(limit_pointer, "cost", "overage", "overage"),
            detail="cost.overage.overage must be a positive integer",
        )
    amount_pointer = _at(limit_pointer, "cost", "overage", "cost")
    amount = _validate_overage_amount(binding, overage.get("cost"), amount_pointer)
    return amount, count, amount_pointer


def _requests_limit_shape(
    terms: EffectivePlanTerms,
    limits: tuple[cabc.Mapping[str, object], ...],
    pointer: str,
) -> tuple[int | decimal.Decimal, int, str]:
    """Validate the single ``requests`` limit and return its overage terms."""
    binding = terms.binding
    if len(limits) != 1:
        _refuse(
            binding,
            reason="limit_count",
            metric=_OPERATION_METRIC,
            pointer=pointer,
            detail=f"expected exactly one requests limit, found {len(limits)}",
        )
    limit = limits[0]
    limit_pointer = _at(pointer, 0)
    _validate_limit_flags(binding, limit, limit_pointer)
    return _overage_price(binding, limit, limit_pointer)


def _rate_from_overage(
    terms: EffectivePlanTerms,
    amount: int | decimal.Decimal,
    count: int,
    pointer: str,
) -> MeteredRate:
    """Convert a validated overage price into a whole-minor-unit request rate."""
    binding = terms.binding
    try:
        rate = major_amount_rate(amount, count, UsageUnit.REQUEST, terms.currency)
    except AmountRangeError as exc:
        _refuse(
            binding,
            reason="amount_range",
            metric=_OPERATION_METRIC,
            pointer=pointer,
            detail=str(exc),
        )
    if rate.per_units != 1:
        _refuse(
            binding,
            reason="rate_granularity",
            metric=_OPERATION_METRIC,
            pointer=pointer,
            detail=(
                f"reduced rate {rate.amount_minor}/{rate.per_units} is not a "
                "whole price per request"
            ),
        )
    return rate


def plan_rates(terms: EffectivePlanTerms) -> dict[str, MeteredRate]:
    """Return the ``requests`` rate for a plan operation or refuse it.

    Checks run in D4's fixed order: metric set (other quota metrics, then a
    missing ``requests`` quota), request limit shape (count, custom, max, cost
    and overage), throughput rates, amount range, then rate granularity.

    Parameters
    ----------
    terms : EffectivePlanTerms
        Merged terms returned by `effective_plan_terms`.

    Returns
    -------
    dict[str, MeteredRate]
        Single-metric mapping holding the exact ``requests`` rate.

    Raises
    ------
    Sla4OaiPricingError
        If any D4 condition fails.
    """  # ruff: ignore[docstring-extraneous-exception]  # Raised through _refuse.
    binding = terms.binding
    _reject_other_metrics(terms)
    if _OPERATION_METRIC not in terms.quotas:
        _refuse(
            binding,
            reason="missing_requests_quota",
            metric=_OPERATION_METRIC,
            pointer=json_pointer("plans", binding.plan, "quotas", binding.path),
            detail="plan defines no requests quota for the bound operation",
        )
    amount, count, amount_pointer = _requests_limit_shape(
        terms,
        terms.quotas[_OPERATION_METRIC],
        terms.quota_pointers[_OPERATION_METRIC],
    )
    _reject_throughput_cost(terms)
    rate = _rate_from_overage(terms, amount, count, amount_pointer)
    return {_OPERATION_METRIC: rate}


# pylint: disable-next=too-many-arguments  # Snapshot provenance fields are the public contract.
def snapshot_from_plan(  # ruff: ignore[too-many-arguments]  # Snapshot provenance fields are the public contract.
    document: Sla4OaiDocument,
    binding: PlanBinding,
    *,
    subject: PricingSubject,
    source_document: SourceDocument,
    openapi_uri: str,
    sla_uri: str,
    retrieved_at: dt.datetime,
) -> PricingSnapshot:
    """Build the pricing snapshot ingested from one plan operation.

    Parameters
    ----------
    document : Sla4OaiDocument
        Parsed plans document.
    binding : PlanBinding
        Plan, path, and method being ingested.
    subject : PricingSubject
        Priced subject the snapshot applies to.
    source_document : SourceDocument
        Verbatim plans document and bare media type.
    openapi_uri : str
        Configured OpenAPI document URI from the binding.
    sla_uri : str
        Resolved plans URI before any redirects.
    retrieved_at : dt.datetime
        Timezone-aware instant the plans document was retrieved.

    Returns
    -------
    PricingSnapshot
        Undated revision snapshot holding provenance metadata.

    Raises
    ------
    Sla4OaiPricingError
        If the plan cannot be priced under D4 and D5.
    """  # ruff: ignore[docstring-extraneous-exception]  # Raised through effective_plan_terms and plan_rates.
    terms = effective_plan_terms(document, binding)
    rates = plan_rates(terms)
    return PricingSnapshot(
        service_kind=subject.service_kind,
        provider_name=subject.provider_name,
        model=subject.model,
        operation=subject.operation,
        source_kind=PricingSourceKind.SLA4OAI_PLAN,
        currency=terms.currency,
        rates=rates,
        retrieved_at=retrieved_at,
        effective_from=None,
        source_document=source_document,
        source_metadata={
            "openapi_uri": openapi_uri,
            "sla_uri": sla_uri,
            "sla4oai_plan": binding.plan,
            "sla4oai_path": binding.path,
            "sla4oai_method": binding.method,
        },
    )

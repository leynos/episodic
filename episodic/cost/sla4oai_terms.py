"""Merged pricing terms for the research SLA4OAI dialect (decisions D4, D5).

This module resolves a bound plan operation's pricing, quotas, and rates by
merging global and plan levels and validating the plan's own pricing object.
"""

import collections.abc as cabc
import dataclasses as dc
import decimal
import re
import types
import typing as typ

from episodic.cost.pricing_amounts import MINOR_UNIT_EXPONENTS
from episodic.cost.primitives import CostAccountingError, CurrencyCode
from episodic.cost.sla4oai_document import Sla4OaiDocument, Sla4OaiPlan, json_pointer

__all__ = [
    "EffectivePlanTerms",
    "PlanBinding",
    "Sla4OaiPricingError",
    "effective_plan_terms",
]


@dc.dataclass(frozen=True, slots=True)
class PlanBinding:
    """The plan key, exact OpenAPI path, and lower-case method one binding ingests."""

    plan: str
    path: str
    method: str


class Sla4OaiPricingError(CostAccountingError):
    """Raised when a plan cannot be priced exactly by today's engine.

    Attributes
    ----------
    plan : str
        Plan key that was being priced.
    path : str
        Bound OpenAPI path.
    method : str
        Bound lower-case HTTP method.
    operation : str
        ``METHOD path`` of the bound operation.
    metric : str
        Metric that failed, or ``"-"`` when no metric applies.
    pointer : str
        RFC 6901 JSON pointer into the plans document.
    reason : str
        Deterministic snake-case reason code.
    category : str
        Bounded refusal category, equal to ``reason``.
    """

    # pylint: disable-next=too-many-arguments  # Refusal context mirrors Sla4OaiPricingError attributes.
    def __init__(  # ruff: ignore[too-many-arguments]  # Refusal context mirrors Sla4OaiPricingError attributes.
        self,
        *,
        plan: str,
        path: str,
        method: str,
        metric: str | None,
        pointer: str,
        reason: str,
        detail: str | None = None,
    ) -> None:
        """Record the refusal location and reason in the message."""
        self.plan = plan
        self.path = path
        self.method = method
        self.operation = f"{method.upper()} {path}"
        self.metric = metric if metric is not None else "-"
        self.pointer = pointer
        self.reason = reason
        self.category = reason
        message = detail if detail is not None else reason.replace("_", " ")
        super().__init__(
            f"SLA4OAI plan {plan!r} cannot price {self.operation} for metric "
            f"{self.metric!r} at {pointer or '/'}: {message} ({reason})."
        )


@dc.dataclass(frozen=True, slots=True)
class EffectivePlanTerms:
    """Merged pricing terms for one plan operation.

    Attributes
    ----------
    binding : PlanBinding
        Plan, path, and method these terms were resolved for.
    currency : CurrencyCode
        Effective currency after defaulting and validation.
    pricing, pricing_pointers
        Effective pricing mapping and its per-field JSON pointers.
    quotas, quota_pointers
        Effective quota limits per metric and their list JSON pointers.
    rates, rate_pointers
        Effective rate limits per metric and their list JSON pointers.
    """

    binding: PlanBinding
    currency: CurrencyCode
    pricing: cabc.Mapping[str, object]
    pricing_pointers: cabc.Mapping[str, str]
    quotas: cabc.Mapping[str, tuple[cabc.Mapping[str, object], ...]]
    quota_pointers: cabc.Mapping[str, str]
    rates: cabc.Mapping[str, tuple[cabc.Mapping[str, object], ...]]
    rate_pointers: cabc.Mapping[str, str]


# pylint: disable-next=too-many-arguments  # Refusal context fields are the error contract.
def _refuse(  # ruff: ignore[too-many-arguments]  # Refusal context fields are the error contract.
    binding: PlanBinding,
    *,
    reason: str,
    pointer: str,
    metric: str | None = None,
    detail: str | None = None,
) -> typ.NoReturn:
    """Raise the typed pricing refusal for one binding."""
    raise Sla4OaiPricingError(
        plan=binding.plan,
        path=binding.path,
        method=binding.method,
        metric=metric,
        pointer=pointer,
        reason=reason,
        detail=detail,
    )


def _at(pointer: str, *tokens: str | int) -> str:
    """Append JSON pointer tokens to an existing pointer."""
    return f"{pointer}{json_pointer(*tokens)}"


def _merge_pricing(
    document: Sla4OaiDocument,
    plan: Sla4OaiPlan,
    binding: PlanBinding,
) -> tuple[dict[str, object], dict[str, str]]:
    """Merge global and plan pricing field by field, refusing ambiguity."""
    merged: dict[str, object] = {}
    pointers: dict[str, str] = {}
    for key, value in document.pricing.items():
        if value is not None:
            merged[key] = value
            pointers[key] = json_pointer("pricing", key)
    if plan.pricing is None:
        return merged, pointers
    plan_pointer = json_pointer("plans", binding.plan, "pricing")
    for key, value in document.pricing.items():
        if value is not None and key not in plan.pricing:
            _refuse(
                binding,
                reason="pricing_ambiguous",
                pointer=_at(plan_pointer, key),
                detail=f"plan pricing omits the global {key!r} field",
            )
    for key, value in plan.pricing.items():
        merged[key] = value
        pointers[key] = _at(plan_pointer, key)
    return merged, pointers


def _effective_currency(
    binding: PlanBinding,
    pricing: cabc.Mapping[str, object],
    pointers: cabc.Mapping[str, str],
) -> CurrencyCode:
    """Validate the effective currency, defaulting a missing one to USD."""
    raw = pricing.get("currency")
    if raw is None:
        return CurrencyCode("USD")
    pointer = pointers.get("currency", json_pointer("pricing", "currency"))
    if type(raw) is not str:
        _refuse(
            binding,
            reason="pricing_invalid",
            pointer=pointer,
            detail="pricing.currency must be a string",
        )
    if raw not in MINOR_UNIT_EXPONENTS:
        _refuse(
            binding,
            reason="unsupported_currency",
            pointer=pointer,
            detail=f"currency {raw!r} has no supported minor-unit exponent",
        )
    return CurrencyCode(raw)


def _validate_pricing_custom(
    binding: PlanBinding,
    pricing: cabc.Mapping[str, object],
    pointers: cabc.Mapping[str, str],
) -> None:
    """Validate that the plan's custom-pricing flag is absent or false."""
    custom = pricing.get("custom")
    if custom is None:
        return
    pointer = pointers.get("custom", json_pointer("pricing", "custom"))
    if type(custom) is not bool:
        _refuse(
            binding,
            reason="pricing_invalid",
            pointer=pointer,
            detail="pricing.custom must be a boolean",
        )
    if custom:
        _refuse(
            binding,
            reason="pricing_custom",
            pointer=pointer,
            detail="custom pricing is not supported",
        )


def _validate_pricing_cost(
    binding: PlanBinding,
    pricing: cabc.Mapping[str, object],
    pointers: cabc.Mapping[str, str],
) -> None:
    """Validate that the plan's fixed pricing cost is absent or zero."""
    cost = pricing.get("cost")
    if cost is None:
        return
    pointer = pointers.get("cost", json_pointer("pricing", "cost"))
    if type(cost) is str and cost == "custom":
        _refuse(
            binding,
            reason="pricing_cost_custom",
            pointer=pointer,
            detail="custom pricing is not supported",
        )
    if type(cost) is bool or not isinstance(cost, (int, decimal.Decimal)):
        _refuse(
            binding,
            reason="pricing_invalid",
            pointer=pointer,
            detail="pricing.cost must be a number or 'custom'",
        )
    if isinstance(cost, decimal.Decimal) and not cost.is_finite():
        _refuse(
            binding,
            reason="pricing_invalid",
            pointer=pointer,
            detail="pricing.cost must be finite",
        )
    if cost != 0:
        _refuse(
            binding,
            reason="pricing_cost_nonzero",
            pointer=pointer,
            detail="pricing.cost must be absent or zero",
        )


def _validate_pricing(
    binding: PlanBinding,
    pricing: cabc.Mapping[str, object],
    pointers: cabc.Mapping[str, str],
) -> CurrencyCode:
    """Validate effective plan pricing and return its currency."""
    _validate_pricing_custom(binding, pricing, pointers)
    _validate_pricing_cost(binding, pricing, pointers)
    return _effective_currency(binding, pricing, pointers)


def _glob_matches(pattern: str, path: str) -> bool:
    """Return whether a pattern with ``*`` wildcards matches *path*."""
    regex = "".join(
        ".*" if character == "*" else re.escape(character) for character in pattern
    )
    return re.fullmatch(regex, path) is not None


def _method_metrics(
    methods: cabc.Mapping[str, object],
    binding: PlanBinding,
    tokens: tuple[str, ...],
) -> dict[str, tuple[tuple[cabc.Mapping[str, object], ...], str]]:
    """Return limits and pointers for the bound method at one path level."""
    entries: dict[str, tuple[tuple[cabc.Mapping[str, object], ...], str]] = {}
    for key in (binding.method, "all"):
        if key not in methods:
            continue
        metrics = methods[key]
        if not isinstance(metrics, cabc.Mapping):
            continue
        metric_map = typ.cast("cabc.Mapping[str, object]", metrics)
        for metric, limits in metric_map.items():
            if metric in entries:
                _refuse(
                    binding,
                    reason="method_ambiguous",
                    metric=metric,
                    pointer=json_pointer(*tokens, key, metric),
                    detail=(
                        f"both method {binding.method!r} and 'all' define "
                        f"metric {metric!r}"
                    ),
                )
            entries[metric] = (
                tuple(typ.cast("cabc.Sequence[cabc.Mapping[str, object]]", limits)),
                json_pointer(*tokens, key, metric),
            )
    return entries


def _level_metrics(
    section: cabc.Mapping[str, object],
    binding: PlanBinding,
    tokens: tuple[str, ...],
) -> dict[str, tuple[tuple[cabc.Mapping[str, object], ...], str]]:
    """Return bound-operation limits at one document level."""
    exact: cabc.Mapping[str, object] | None = None
    for path_key, methods in section.items():
        if path_key == binding.path:
            exact = typ.cast("cabc.Mapping[str, object]", methods)
        elif "*" in path_key and _glob_matches(path_key, binding.path):
            _refuse(
                binding,
                reason="path_glob_match",
                pointer=json_pointer(*tokens, path_key),
                detail=f"globbed path {path_key!r} matches the bound path",
            )
    if exact is None:
        return {}
    return _method_metrics(exact, binding, (*tokens, binding.path))


def _effective_limits(
    document: Sla4OaiDocument,
    plan: Sla4OaiPlan,
    binding: PlanBinding,
    *,
    name: str,
) -> tuple[dict[str, tuple[cabc.Mapping[str, object], ...]], dict[str, str]]:
    """Merge global and plan quotas or rates per metric for the bound operation."""
    global_section = document.quotas if name == "quotas" else document.rates
    plan_section = plan.quotas if name == "quotas" else plan.rates
    merged = _level_metrics(global_section, binding, (name,))
    merged.update(_level_metrics(plan_section, binding, ("plans", binding.plan, name)))
    limits = {metric: pair[0] for metric, pair in merged.items()}
    pointers = {metric: pair[1] for metric, pair in merged.items()}
    return limits, pointers


def effective_plan_terms(
    document: Sla4OaiDocument,
    binding: PlanBinding,
) -> EffectivePlanTerms:
    """Resolve merged pricing, quota, and rate terms for one plan operation.

    Parameters
    ----------
    document : Sla4OaiDocument
        Parsed research-dialect plans document.
    binding : PlanBinding
        Plan name, exact path, and lower-case method to resolve.

    Returns
    -------
    EffectivePlanTerms
        Effective terms with JSON pointers for every retained field.

    Raises
    ------
    Sla4OaiPricingError
        If the plan is missing, its pricing is ambiguous or unsupported, or a
        globbed path or ambiguous method applies to the bound operation.
    """  # ruff: ignore[docstring-extraneous-exception]  # Raised through _refuse.
    plan = document.plans.get(binding.plan)
    if plan is None:
        _refuse(
            binding,
            reason="plan_missing",
            pointer=json_pointer("plans"),
            detail=f"plan {binding.plan!r} is not defined",
        )
    pricing, pricing_pointers = _merge_pricing(document, plan, binding)
    currency = _validate_pricing(binding, pricing, pricing_pointers)
    quotas, quota_pointers = _effective_limits(document, plan, binding, name="quotas")
    rates, rate_pointers = _effective_limits(document, plan, binding, name="rates")
    return EffectivePlanTerms(
        binding=binding,
        currency=currency,
        pricing=types.MappingProxyType(pricing),
        pricing_pointers=types.MappingProxyType(pricing_pointers),
        quotas=types.MappingProxyType(quotas),
        quota_pointers=types.MappingProxyType(quota_pointers),
        rates=types.MappingProxyType(rates),
        rate_pointers=types.MappingProxyType(rate_pointers),
    )

"""Merged pricing terms for the research SLA4OAI dialect (decisions D4, D5).

This module resolves a bound plan operation's pricing, quotas, and rates by
merging global and plan levels and validating the plan's own pricing object.
"""

import collections.abc as cabc
import dataclasses as dc
import decimal
import types
import typing as typ

from episodic.cost.pricing_amounts import MINOR_UNIT_EXPONENTS
from episodic.cost.primitives import CurrencyCode
from episodic.cost.sla4oai_document import Sla4OaiDocument, Sla4OaiPlan, json_pointer
from episodic.cost.sla4oai_refusals import _at, _RefusalExtra, _refuse

__all__ = [
    "EffectivePlanTerms",
    "PlanBinding",
    "effective_plan_terms",
]


@dc.dataclass(frozen=True, slots=True)
class PlanBinding:
    """The plan key, exact OpenAPI path, and lower-case method one binding ingests."""

    plan: str
    path: str
    method: str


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


def _include_global_pricing(
    document: Sla4OaiDocument,
    merged: dict[str, object],
    pointers: dict[str, str],
) -> None:
    """Copy non-null global pricing fields into the merged mapping."""
    for key, value in document.pricing.items():
        if value is not None:
            merged[key] = value
            pointers[key] = json_pointer("pricing", key)


_SAFE_PRICING_KEYS = frozenset({"currency", "cost", "custom"})


def _require_plan_covers_global(
    document: Sla4OaiDocument,
    plan_pricing: cabc.Mapping[str, object],
    binding: PlanBinding,
    plan_pointer: str,
) -> None:
    """Refuse a plan that omits a global pricing field instead of overriding it."""
    for key in document.pricing:
        if document.pricing[key] is not None and key not in plan_pricing:
            pointer = (
                _at(plan_pointer, key) if key in _SAFE_PRICING_KEYS else plan_pointer
            )
            _refuse(
                binding,
                reason="pricing_ambiguous",
                pointer=pointer,
                extra=_RefusalExtra(detail="plan pricing omits a global pricing field"),
            )


def _include_plan_pricing(
    plan_pricing: cabc.Mapping[str, object],
    plan_pointer: str,
    merged: dict[str, object],
    pointers: dict[str, str],
) -> None:
    """Copy plan pricing fields into the merged mapping with plan pointers."""
    for key, value in plan_pricing.items():
        merged[key] = value
        pointers[key] = _at(plan_pointer, key)


def _merge_pricing(
    document: Sla4OaiDocument,
    plan: Sla4OaiPlan,
    binding: PlanBinding,
) -> tuple[dict[str, object], dict[str, str]]:
    """Merge global and plan pricing field by field, refusing ambiguity."""
    merged: dict[str, object] = {}
    pointers: dict[str, str] = {}
    _include_global_pricing(document, merged, pointers)
    plan_pricing = plan.pricing
    if plan_pricing is None:
        return merged, pointers
    plan_pointer = json_pointer("plans", binding.plan, "pricing")
    _require_plan_covers_global(document, plan_pricing, binding, plan_pointer)
    _include_plan_pricing(plan_pricing, plan_pointer, merged, pointers)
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
            extra=_RefusalExtra(detail="pricing.currency must be a string"),
        )
    if raw not in MINOR_UNIT_EXPONENTS:
        _refuse(
            binding,
            reason="unsupported_currency",
            pointer=pointer,
            extra=_RefusalExtra(
                detail="pricing.currency has no supported minor-unit exponent"
            ),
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
            extra=_RefusalExtra(detail="pricing.custom must be a boolean"),
        )
    if custom:
        _refuse(
            binding,
            reason="pricing_custom",
            pointer=pointer,
            extra=_RefusalExtra(detail="custom pricing is not supported"),
        )


def _reject_custom_pricing_cost(
    binding: PlanBinding,
    cost: object,
    pointer: str,
) -> None:
    """Refuse the explicit ``custom`` pricing-cost spelling."""
    if type(cost) is str and cost == "custom":
        _refuse(
            binding,
            reason="pricing_cost_custom",
            pointer=pointer,
            extra=_RefusalExtra(detail="custom pricing is not supported"),
        )


def _refuse_pricing_invalid(binding: PlanBinding, pointer: str, detail: str) -> None:
    """Refuse invalid pricing with a concise explanation."""
    _refuse(
        binding,
        reason="pricing_invalid",
        pointer=pointer,
        extra=_RefusalExtra(detail=detail),
    )


def _require_numeric_pricing_cost(
    binding: PlanBinding,
    cost: object,
    pointer: str,
) -> None:
    """Require a finite integer or Decimal pricing cost."""
    if type(cost) is bool or not isinstance(cost, (int, decimal.Decimal)):
        _refuse_pricing_invalid(
            binding,
            pointer,
            "pricing.cost must be a number or 'custom'",
        )
    if isinstance(cost, decimal.Decimal) and not cost.is_finite():
        _refuse_pricing_invalid(binding, pointer, "pricing.cost must be finite")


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
    _reject_custom_pricing_cost(binding, cost, pointer)
    _require_numeric_pricing_cost(binding, cost, pointer)
    if cost != 0:
        _refuse(
            binding,
            reason="pricing_cost_nonzero",
            pointer=pointer,
            extra=_RefusalExtra(detail="pricing.cost must be absent or zero"),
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
    """Return whether a ``*`` wildcard pattern matches *path* in bounded time."""
    parts = pattern.split("*")
    if len(parts) == 1:
        return path == pattern
    if not path.startswith(parts[0]):
        return False
    position = len(parts[0])
    for part in parts[1:-1]:
        found = path.find(part, position)
        if found == -1:
            return False
        position = found + len(part)
    return path.endswith(parts[-1]) and len(path) - len(parts[-1]) >= position


def _method_metric_maps(
    methods: cabc.Mapping[str, object],
    binding: PlanBinding,
) -> cabc.Iterator[tuple[str, cabc.Mapping[str, object]]]:
    """Yield the bound method and ``all`` metric mappings when present."""
    for key in (binding.method, "all"):
        if key in methods and isinstance(methods[key], cabc.Mapping):
            yield key, typ.cast("cabc.Mapping[str, object]", methods[key])


def _method_metrics(
    methods: cabc.Mapping[str, object],
    binding: PlanBinding,
    tokens: tuple[str, ...],
) -> dict[str, tuple[tuple[cabc.Mapping[str, object], ...], str]]:
    """Return limits and pointers for the bound method at one path level."""
    entries: dict[str, tuple[tuple[cabc.Mapping[str, object], ...], str]] = {}
    for key, metric_map in _method_metric_maps(methods, binding):
        for metric, limits in metric_map.items():
            name = str(metric)
            if name in entries:
                _refuse(
                    binding,
                    reason="method_ambiguous",
                    pointer=json_pointer(*tokens, key),
                    extra=_RefusalExtra(
                        metric=name,
                        detail="both the bound method and 'all' define a metric",
                    ),
                )
            metric_pointer = (
                json_pointer(*tokens, key, name)
                if name == "requests"
                else json_pointer(*tokens, key)
            )
            entries[name] = (
                tuple(typ.cast("cabc.Sequence[cabc.Mapping[str, object]]", limits)),
                metric_pointer,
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
                pointer=json_pointer(*tokens),
                extra=_RefusalExtra(detail="a globbed path matches the bound path"),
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
    pointers = {metric: merged[metric][1] for metric in limits}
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
    """  # ruff: ignore[extraneous-docstring-exception]  # Raised through _refuse.
    plan = document.plans.get(binding.plan)
    if plan is None:
        _refuse(
            binding,
            reason="plan_missing",
            pointer=json_pointer("plans"),
            extra=_RefusalExtra(detail=f"plan {binding.plan!r} is not defined"),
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

"""Parse and validate a research-dialect SLA4OAI plans document.

The parser detects the draft dialect, normalizes the research dialect's
context, and checks the structural shapes the pricing rules rely on. Keys the
pricing rules do not use are copied verbatim and left unvalidated.

Examples
--------
>>> document = parse_sla4oai_document({
...     "context": {"version": "0.10.0", "type": "plans"},
...     "plans": {},
... })
>>> document.context.version
'0.10.0'
"""

import collections.abc as cabc
import decimal
import types
import typing as typ

from episodic.cost.pricing_amounts import (
    AmountRangeError,
    decimal_fraction,
    major_amount_rate,
)
from episodic.cost.pricing_snapshot import UsageUnit
from episodic.cost.primitives import CurrencyCode
from episodic.cost.sla4oai_document import (
    SchemaToken,
    Sla4OaiContext,
    Sla4OaiDocument,
    Sla4OaiDocumentError,
    Sla4OaiPlan,
    Sla4OaiUnsupportedDialectError,
    freeze_sla4oai_value,
    safe_json_pointer,
)

__all__ = ["parse_sla4oai_document"]

_DRAFT_KEYS = frozenset({"sla", "sla4oas"})
_SCHEMA_CONTEXT = SchemaToken("context")
_SCHEMA_PLANS = SchemaToken("plans")
_SCHEMA_PRICING = SchemaToken("pricing")
_SCHEMA_QUOTAS = SchemaToken("quotas")
_SCHEMA_RATES = SchemaToken("rates")
_SCHEMA_VERSION = SchemaToken("version")
_SCHEMA_SLA = SchemaToken("sla")
_SCHEMA_ID = SchemaToken("id")
_SCHEMA_API = SchemaToken("api")
_EMPTY: cabc.Mapping[str, object] = types.MappingProxyType({})
_EMPTY_PLANS: cabc.Mapping[str, Sla4OaiPlan] = types.MappingProxyType({})


def _fail(
    pointer: tuple[str | int | SchemaToken, ...],
    message: str,
) -> typ.NoReturn:
    """Raise a document error naming a sanitized JSON pointer."""
    location = safe_json_pointer(*pointer)
    msg = f"{location}: {message}."
    raise Sla4OaiDocumentError(msg)


def _optional_mapping(
    mapping: cabc.Mapping[str, object],
    key: SchemaToken,
    *,
    pointer: tuple[str | int | SchemaToken, ...],
) -> cabc.Mapping[str, object] | None:
    """Return an optional mapping section or raise when it is not a mapping."""
    if key.value not in mapping:
        return None
    value = mapping[key.value]
    if not isinstance(value, cabc.Mapping):
        _fail((*pointer, key), f"{key.value} must be a mapping")
    return typ.cast("cabc.Mapping[str, object]", value)


def _mapping_or_empty(
    mapping: cabc.Mapping[str, object],
    key: SchemaToken,
    *,
    pointer: tuple[str | int | SchemaToken, ...],
) -> cabc.Mapping[str, object]:
    """Return an optional mapping section, defaulting to an empty mapping."""
    value = _optional_mapping(mapping, key, pointer=pointer)
    return _EMPTY if value is None else value


def _context_version(context: cabc.Mapping[str, object]) -> str:
    """Return the normalized version from ``version`` or ``sla``."""
    for key in (_SCHEMA_VERSION, _SCHEMA_SLA):
        if key.value in context and context[key.value] is not None:
            value = context[key.value]
            if type(value) is bool or not isinstance(
                value, (str, int, decimal.Decimal)
            ):
                _fail((_SCHEMA_CONTEXT, key), "version must be a string or number")
            return str(value)
    _fail((_SCHEMA_CONTEXT,), "expected a 'version' or 'sla' value")


def _optional_context_string(
    context: cabc.Mapping[str, object],
    key: SchemaToken,
) -> str | None:
    """Return an optional context string field."""
    value = context.get(key.value)
    if value is None:
        return None
    if type(value) is not str:
        _fail((_SCHEMA_CONTEXT, key), "expected a string")
    return value


def _parse_context(document: cabc.Mapping[str, object]) -> Sla4OaiContext:
    """Parse the dialect-identifying context object."""
    mapping = document.get("context")
    if not isinstance(mapping, cabc.Mapping):
        _fail((_SCHEMA_CONTEXT,), "expected a mapping")
    value = typ.cast("cabc.Mapping[str, object]", mapping)
    version = _context_version(value)
    doc_type = value.get("type")
    if type(doc_type) is not str or doc_type != "plans":
        msg = (
            "SLA4OAI document type is not supported; "
            "expected a research-dialect 'plans' document"
        )
        raise Sla4OaiUnsupportedDialectError(msg)
    return Sla4OaiContext(
        version=version,
        type=doc_type,
        identifier=_optional_context_string(value, _SCHEMA_ID),
        api=_optional_context_string(value, _SCHEMA_API),
    )


def _mapping_items(
    value: object,
    *,
    pointer: tuple[str | int | SchemaToken, ...],
    label: str,
) -> cabc.ItemsView[str, object]:
    """Require a mapping and return its typed items."""
    if not isinstance(value, cabc.Mapping):
        _fail(pointer, label)
    return typ.cast("cabc.Mapping[str, object]", value).items()


def _validate_limit_tree(
    value: object,
    pointer: tuple[str | int | SchemaToken, ...],
) -> None:
    """Validate the path, method, metric, limit-list shape."""
    paths = _mapping_items(value, pointer=pointer, label="expected a mapping")
    for path, methods in paths:
        method_items = _mapping_items(
            methods,
            pointer=(*pointer, path),
            label="expected a mapping of methods",
        )
        for method, metrics in method_items:
            metric_items = _mapping_items(
                metrics,
                pointer=(*pointer, path, method),
                label="expected a mapping of metrics",
            )
            for metric, limits in metric_items:
                _validate_limit_list(
                    limits,
                    pointer=(*pointer, path, method, metric),
                )


def _validate_limit_list(
    value: object,
    *,
    pointer: tuple[str | int | SchemaToken, ...],
) -> None:
    """Validate that one metric's limits are objects in a list."""
    if not isinstance(value, (tuple, list)):
        _fail(pointer, "expected a list of limit objects")
    limit_list = typ.cast("cabc.Sequence[object]", value)
    for index, limit in enumerate(limit_list):
        if not isinstance(limit, cabc.Mapping):
            _fail((*pointer, index), "expected a limit object")


def _check_amount_scale(
    value: object, pointer: tuple[str | int | SchemaToken, ...]
) -> None:
    """Validate the decimal scale of a numeric value."""
    if isinstance(value, decimal.Decimal) and value.is_finite():
        try:
            decimal_fraction(value.copy_abs())
        except AmountRangeError as exc:
            _fail(pointer, str(exc))


def _is_numeric_amount(value: object) -> bool:
    """Return whether a decoded value is a non-boolean number."""
    if type(value) is bool:
        return False
    return isinstance(value, (int, decimal.Decimal))


def _is_negative_or_non_finite(value: int | decimal.Decimal) -> bool:
    """Return whether a cost amount is a pricing refusal, not a parse error."""
    if isinstance(value, decimal.Decimal):
        return not value.is_finite() or value < 0
    return value < 0


def _check_cost_amount(
    value: int | decimal.Decimal,
    pointer: tuple[str | int | SchemaToken, ...],
) -> None:
    """Validate one cost amount against the snapshot rate bounds."""
    if _is_negative_or_non_finite(value):
        return
    try:
        major_amount_rate(value, 1, UsageUnit.REQUEST, CurrencyCode("USD"))
    except AmountRangeError as exc:
        _fail(pointer, str(exc))


def _validate_amount_scales(
    value: object,
    pointer: tuple[str | int | SchemaToken, ...],
) -> None:
    """Check representability of every amount in a pricing-relevant section."""
    match value:
        case cabc.Mapping():
            mapping = typ.cast("cabc.Mapping[str, object]", value)
            for key, item in mapping.items():
                child = (*pointer, key)
                if key == "cost" and _is_numeric_amount(item):
                    _check_cost_amount(
                        typ.cast("int | decimal.Decimal", item),
                        child,
                    )
                _validate_amount_scales(item, child)
        case list() | tuple():
            sequence = typ.cast("cabc.Sequence[object]", value)
            for index, item in enumerate(sequence):
                _validate_amount_scales(item, (*pointer, index))
        case _:
            _check_amount_scale(value, pointer)


def _parse_plan(name: str, value: object) -> Sla4OaiPlan:
    """Parse one plan's pricing-relevant sections."""
    if not isinstance(value, cabc.Mapping):
        _fail((_SCHEMA_PLANS, name), "expected a mapping")
    plan = typ.cast("cabc.Mapping[str, object]", value)
    pointer = (_SCHEMA_PLANS, name)
    pricing = _optional_mapping(plan, _SCHEMA_PRICING, pointer=pointer)
    quotas = _mapping_or_empty(plan, _SCHEMA_QUOTAS, pointer=pointer)
    rates = _mapping_or_empty(plan, _SCHEMA_RATES, pointer=pointer)
    if pricing is not None:
        _validate_amount_scales(pricing, (*pointer, _SCHEMA_PRICING))
    _validate_limit_tree(quotas, (*pointer, _SCHEMA_QUOTAS))
    _validate_limit_tree(rates, (*pointer, _SCHEMA_RATES))
    _validate_amount_scales(quotas, (*pointer, _SCHEMA_QUOTAS))
    _validate_amount_scales(rates, (*pointer, _SCHEMA_RATES))
    return Sla4OaiPlan(
        name=name,
        pricing=pricing,
        quotas=quotas,
        rates=rates,
        raw=plan,
    )


def _parse_plans(
    document: cabc.Mapping[str, object],
) -> cabc.Mapping[str, Sla4OaiPlan]:
    """Parse the document's plans mapping."""
    if "plans" not in document:
        return _EMPTY_PLANS
    value = document["plans"]
    if not isinstance(value, cabc.Mapping):
        _fail((_SCHEMA_PLANS,), "expected a mapping")
    parsed = typ.cast("cabc.Mapping[str, object]", value)
    plans = {name: _parse_plan(name, plan) for name, plan in parsed.items()}
    return types.MappingProxyType(plans)


def parse_sla4oai_document(data: cabc.Mapping[str, object]) -> Sla4OaiDocument:
    """Parse and validate a research-dialect SLA4OAI plans document.

    Parameters
    ----------
    data : collections.abc.Mapping[str, object]
        Decoded document root, for example from
        ``episodic.cost.pricing_catalogue._decoding.decode_document``.

    Returns
    -------
    Sla4OaiDocument
        Frozen document model with pricing-relevant sections validated.

    Raises
    ------
    Sla4OaiUnsupportedDialectError
        If the root uses the 1.0.0 draft dialect or a non-plans context type.
    Sla4OaiDocumentError
        If the document shape, scalar types, or amount scales are invalid.

    Examples
    --------
    >>> document = parse_sla4oai_document({
    ...     "context": {"version": "0.10.0", "type": "plans"},
    ...     "plans": {},
    ... })
    >>> document.plans
    mappingproxy({})
    """
    if not isinstance(data, cabc.Mapping):
        msg = "SLA4OAI document root must be a mapping."
        raise Sla4OaiDocumentError(msg)
    draft_keys = sorted(
        key for key in data if isinstance(key, str) and key in _DRAFT_KEYS
    )
    if draft_keys:
        joined = ", ".join(draft_keys)
        msg = (
            f"SLA4OAI 1.0.0 draft documents (root {joined}) are not supported; "
            "publish the research 0.10.0 plans dialect with a 'context' object."
        )
        raise Sla4OaiUnsupportedDialectError(msg)
    raw = typ.cast("cabc.Mapping[str, object]", freeze_sla4oai_value(data))
    context = _parse_context(raw)
    pricing = _optional_mapping(raw, _SCHEMA_PRICING, pointer=())
    quotas = _mapping_or_empty(raw, _SCHEMA_QUOTAS, pointer=())
    rates = _mapping_or_empty(raw, _SCHEMA_RATES, pointer=())
    if pricing is not None:
        _validate_amount_scales(pricing, (_SCHEMA_PRICING,))
    _validate_limit_tree(quotas, (_SCHEMA_QUOTAS,))
    _validate_limit_tree(rates, (_SCHEMA_RATES,))
    _validate_amount_scales(quotas, (_SCHEMA_QUOTAS,))
    _validate_amount_scales(rates, (_SCHEMA_RATES,))
    plans = _parse_plans(raw)
    return Sla4OaiDocument(
        context=context,
        pricing=pricing if pricing is not None else _EMPTY,
        quotas=quotas,
        rates=rates,
        plans=plans,
        raw=raw,
    )

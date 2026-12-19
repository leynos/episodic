"""Frozen domain model for the research SLA4OAI 0.10 plans dialect.

The model keeps the parsed document deeply immutable so pricing rules can read
it without copying, and keeps every unrecognized key so nothing the evaluator
published is lost or silently validated.

Examples
--------
>>> context = Sla4OaiContext(version="0.10.0", type="plans")
>>> context.type
'plans'
"""

import collections.abc as cabc
import dataclasses as dc
import decimal
import types

from episodic.cost.primitives import CostAccountingError

__all__ = [
    "Sla4OaiContext",
    "Sla4OaiDocument",
    "Sla4OaiDocumentError",
    "Sla4OaiPlan",
    "Sla4OaiUnsupportedDialectError",
    "freeze_sla4oai_value",
    "json_pointer",
]


class Sla4OaiDocumentError(CostAccountingError):
    """Raised when a document is not a valid SLA4OAI plans document."""


class Sla4OaiUnsupportedDialectError(Sla4OaiDocumentError):
    """Raised when a document is not the supported research plans dialect."""


def json_pointer(*tokens: str | int) -> str:
    """Return the RFC 6901 JSON pointer for *tokens*.

    Returns
    -------
    str
        Escaped JSON pointer text beginning with ``/``.

    Examples
    --------
    >>> json_pointer("plans", "metered", "/evaluations", "post")
    '/plans/metered/~1evaluations/post'
    """
    return "".join(
        "/" + str(token).replace("~", "~0").replace("/", "~1") for token in tokens
    )


def freeze_sla4oai_value(
    value: object,
    *,
    pointer: tuple[str | int, ...] = (),
) -> object:
    """Return a deeply immutable copy of a decoded document value.

    Parameters
    ----------
    value : object
        Decoded JSON or YAML value.
    pointer : tuple[str or int], optional
        JSON pointer tokens leading to *value*, used in error messages.

    Returns
    -------
    object
        Mappings become read-only proxies, sequences become tuples, and JSON
        scalars are returned unchanged.

    Raises
    ------
    Sla4OaiDocumentError
        If a mapping has a non-string key or a value is outside the decoded
        JSON scalar set.
    """
    location = json_pointer(*pointer) or "/"
    match value:
        case cabc.Mapping():
            frozen: dict[str, object] = {}
            for key, item in value.items():
                if type(key) is not str:
                    msg = f"{location}: mapping key {key!r} must be a string."
                    raise Sla4OaiDocumentError(msg)
                frozen[key] = freeze_sla4oai_value(item, pointer=(*pointer, key))
            return types.MappingProxyType(frozen)
        case list() | tuple():
            return tuple(
                freeze_sla4oai_value(item, pointer=(*pointer, index))
                for index, item in enumerate(value)
            )
        case str() | int() | bool() | decimal.Decimal() | None:
            return value
        case _:
            msg = f"{location}: unsupported value type {type(value).__name__}."
            raise Sla4OaiDocumentError(msg)


@dc.dataclass(frozen=True, slots=True)
class Sla4OaiContext:
    """Context block identifying dialect and document type.

    Attributes
    ----------
    version : str
        Normalized dialect version, for example ``"0.10.0"``.
    type : str
        Document type; the supported dialect requires ``"plans"``.
    identifier : str or None
        Optional document identifier.
    api : str or None
        Optional API identifier.
    """

    version: str
    type: str
    identifier: str | None = None
    api: str | None = None


@dc.dataclass(frozen=True, slots=True)
class Sla4OaiPlan:
    """One plan's pricing-relevant sections.

    Attributes
    ----------
    name : str
        Plan key from the document's ``plans`` mapping.
    pricing : Mapping[str, object] or None
        The plan's own pricing object, or ``None`` when it has none.
    quotas : Mapping[str, object]
        The plan's quota section, or an empty mapping.
    rates : Mapping[str, object]
        The plan's rate section, or an empty mapping.
    raw : Mapping[str, object]
        The plan's complete document, copied and frozen.
    """

    name: str
    pricing: cabc.Mapping[str, object] | None
    quotas: cabc.Mapping[str, object]
    rates: cabc.Mapping[str, object]
    raw: cabc.Mapping[str, object]


@dc.dataclass(frozen=True, slots=True)
class Sla4OaiDocument:
    """A research-dialect SLA4OAI plans document.

    Attributes
    ----------
    context : Sla4OaiContext
        Normalized dialect context.
    pricing : Mapping[str, object]
        Global pricing defaults, or an empty mapping.
    quotas : Mapping[str, object]
        Global quota defaults, or an empty mapping.
    rates : Mapping[str, object]
        Global rate defaults, or an empty mapping.
    plans : Mapping[str, Sla4OaiPlan]
        Plans keyed by name.
    raw : Mapping[str, object]
        The complete document, copied and frozen.
    """

    context: Sla4OaiContext
    pricing: cabc.Mapping[str, object]
    quotas: cabc.Mapping[str, object]
    rates: cabc.Mapping[str, object]
    plans: cabc.Mapping[str, Sla4OaiPlan]
    raw: cabc.Mapping[str, object]

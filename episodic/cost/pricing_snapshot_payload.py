"""Serialize immutable pricing snapshots into durable event payloads.

A generated draft records the pricing snapshot selected at its captured call
instant inside the ``draft.generated`` event payload. Pinning and reclamation
read that embedded snapshot instead of resolving the catalogue again, so a
crash between the event commit and the pin commit, or a later rate-card edit
or removal, cannot change the draft's cost.

Decoding is strict: a malformed payload or a snapshot whose recomputed content
hash disagrees with the recorded one returns ``None`` so callers can treat the
event as unledgered rather than guess a price.

Examples
--------
>>> import datetime as dt
>>> from episodic.cost.pricing_snapshot import (
...     MeteredRate, PricedService, PricingSnapshot, UsageUnit,
... )
>>> from episodic.cost.primitives import CurrencyCode, PricingSourceKind
>>> snapshot = PricingSnapshot(
...     service_kind=PricedService.LLM,
...     provider_name="openai",
...     model="gpt-4o-mini",
...     operation="chat_completions",
...     source_kind=PricingSourceKind.PROVIDER_RATE_CARD,
...     currency=CurrencyCode("USD"),
...     rates={"input_tokens": MeteredRate.reduced(15, 1_000_000, UsageUnit.TOKEN)},
...     retrieved_at=dt.datetime(2026, 5, 1, tzinfo=dt.UTC),
... )
>>> pricing_snapshot_from_payload(pricing_snapshot_payload(snapshot)) == snapshot
True
"""

import collections.abc as cabc
import typing as typ

from episodic.cost._time import parse_instant
from episodic.cost.pricing_snapshot import PricingSnapshot
from episodic.cost.pricing_snapshot_hash import canonical_rates
from episodic.cost.pricing_snapshot_values import (
    MeteredRate,
    PricedService,
    SourceDocument,
    UsageUnit,
)
from episodic.cost.primitives import CurrencyCode, PricingSourceKind

if typ.TYPE_CHECKING:
    import datetime as dt

_TIMESTAMP_ERROR = "pricing snapshot timestamps must include timezone information."
_RATE_KEYS = frozenset({"amount_minor", "per_units", "unit"})
_DOCUMENT_KEYS = frozenset({"media_type", "content"})
_REQUIRED_KEYS = frozenset({
    "schema_version",
    "service_kind",
    "provider_name",
    "model",
    "operation",
    "source_kind",
    "currency",
    "rates",
    "source_metadata",
    "retrieved_at",
    "effective_from",
    "source_document",
    "content_hash",
})


def pricing_snapshot_payload(snapshot: PricingSnapshot) -> dict[str, object]:
    """Build the JSON-compatible payload embedding *snapshot*.

    Parameters
    ----------
    snapshot : PricingSnapshot
        Immutable pricing snapshot to embed in an event payload.

    Returns
    -------
    dict[str, object]
        JSON-compatible mapping holding every snapshot field, including the
        verbatim source document and the content hash.
    """
    document = snapshot.source_document
    return {
        "schema_version": snapshot.schema_version,
        "service_kind": str(snapshot.service_kind),
        "provider_name": snapshot.provider_name,
        "model": snapshot.model,
        "operation": snapshot.operation,
        "source_kind": str(snapshot.source_kind),
        "currency": str(snapshot.currency),
        "rates": canonical_rates(snapshot.rates),
        "source_metadata": dict(snapshot.source_metadata),
        "retrieved_at": snapshot.retrieved_at.isoformat(),
        "effective_from": (
            None
            if snapshot.effective_from is None
            else snapshot.effective_from.isoformat()
        ),
        "source_document": (
            None
            if document is None
            else {"media_type": document.media_type, "content": document.content}
        ),
        "content_hash": snapshot.content_hash,
    }


def pricing_snapshot_from_payload(value: object) -> PricingSnapshot | None:
    """Decode an embedded snapshot payload, refusing malformed content.

    Parameters
    ----------
    value : object
        Decoded ``pricing_snapshot`` value from a ``draft.generated`` payload.

    Returns
    -------
    PricingSnapshot | None
        The rebuilt snapshot when every field is valid and its content hash
        matches, otherwise ``None``.
    """
    if not isinstance(value, cabc.Mapping):
        return None
    mapping = typ.cast("cabc.Mapping[object, object]", value)
    if set(mapping) != _REQUIRED_KEYS:
        return None
    try:
        snapshot = _snapshot_from_mapping(mapping)
    except KeyError, TypeError, ValueError:
        return None
    if snapshot.content_hash != mapping.get("content_hash"):
        return None
    return snapshot


def _snapshot_from_mapping(
    mapping: cabc.Mapping[object, object],
) -> PricingSnapshot:
    """Construct one snapshot from a validated payload mapping."""
    return PricingSnapshot(
        service_kind=PricedService(_required_string(mapping, "service_kind")),
        provider_name=_required_string(mapping, "provider_name"),
        model=_required_string(mapping, "model"),
        operation=_required_string(mapping, "operation"),
        source_kind=PricingSourceKind(_required_string(mapping, "source_kind")),
        currency=CurrencyCode(_required_string(mapping, "currency")),
        rates=_rates_from_payload(mapping["rates"]),
        source_metadata=_string_mapping(mapping["source_metadata"]),
        retrieved_at=_instant_from_payload(mapping["retrieved_at"]),
        effective_from=_optional_instant(mapping["effective_from"]),
        source_document=_source_document_from_payload(mapping["source_document"]),
        schema_version=_integer(mapping["schema_version"]),
    )


def _required_string(mapping: cabc.Mapping[object, object], key: str) -> str:
    """Return a non-blank string value from the payload mapping."""
    value = mapping[key]
    if not isinstance(value, str) or not value.strip():
        msg = f"pricing snapshot field {key!r} must be a non-empty string."
        raise TypeError(msg)
    return value


def _string_mapping(value: object) -> dict[str, str]:
    """Decode an optional string-to-string mapping."""
    if not isinstance(value, cabc.Mapping):
        msg = "source_metadata must be a string mapping."
        raise TypeError(msg)
    mapping = typ.cast("cabc.Mapping[object, object]", value)
    if not all(
        isinstance(key, str) and isinstance(item, str) for key, item in mapping.items()
    ):
        msg = "source_metadata must be a string mapping."
        raise TypeError(msg)
    return typ.cast("dict[str, str]", dict(mapping))


def _integer(value: object) -> int:
    """Return a non-boolean integer value."""
    if isinstance(value, bool) or not isinstance(value, int):
        msg = "pricing snapshot schema_version must be an integer."
        raise TypeError(msg)
    return value


def _is_int(value: object) -> bool:
    """Return whether *value* is a non-boolean integer."""
    return isinstance(value, int) and not isinstance(value, bool)


def _instant_from_payload(value: object) -> dt.datetime:
    """Decode one required timezone-aware ISO-8601 instant."""
    if not isinstance(value, str):
        msg = "pricing snapshot instants must be ISO-8601 strings."
        raise TypeError(msg)
    return parse_instant(value, error_message=_TIMESTAMP_ERROR)


def _optional_instant(value: object) -> dt.datetime | None:
    """Decode an optional timezone-aware ISO-8601 instant."""
    return None if value is None else _instant_from_payload(value)


def _rates_from_payload(value: object) -> dict[str, MeteredRate]:
    """Decode the exact-rate mapping from a payload."""
    if not isinstance(value, cabc.Mapping):
        msg = "pricing snapshot rates must be a mapping."
        raise TypeError(msg)
    rates: dict[str, MeteredRate] = {}
    for metric, raw in typ.cast("cabc.Mapping[object, object]", value).items():
        if not isinstance(metric, str):
            msg = "rate metric names must be strings."
            raise TypeError(msg)
        rates[metric] = _rate_from_payload(raw)
    return rates


def _rate_from_payload(value: object) -> MeteredRate:
    """Decode one exact meter rate from a payload."""
    if not isinstance(value, cabc.Mapping):
        msg = "pricing snapshot rate must be a mapping."
        raise TypeError(msg)
    mapping = typ.cast("cabc.Mapping[object, object]", value)
    if set(mapping) != _RATE_KEYS:
        msg = "pricing snapshot rate must hold amount_minor, per_units, and unit."
        raise TypeError(msg)
    amount_minor = _rate_int(mapping["amount_minor"])
    per_units = _rate_int(mapping["per_units"])
    unit = mapping["unit"]
    if not isinstance(unit, str):
        msg = "pricing snapshot rate unit must be a string."
        raise TypeError(msg)
    return MeteredRate(amount_minor, per_units, UsageUnit(unit))


def _rate_int(value: object) -> int:
    """Return a non-boolean integer rate component."""
    if not _is_int(value):
        msg = "pricing snapshot rate components must be integers."
        raise TypeError(msg)
    return typ.cast("int", value)


def _source_document_from_payload(value: object) -> SourceDocument | None:
    """Decode an optional verbatim source document."""
    if not isinstance(value, cabc.Mapping):
        if value is None:
            return None
        msg = "source_document must be a mapping or null."
        raise TypeError(msg)
    mapping = typ.cast("cabc.Mapping[object, object]", value)
    if set(mapping) != _DOCUMENT_KEYS:
        msg = "source_document must hold media_type and content."
        raise TypeError(msg)
    return SourceDocument(
        media_type=_document_text(mapping, "media_type"),
        content=_document_text(mapping, "content"),
    )


def _document_text(mapping: cabc.Mapping[object, object], key: str) -> str:
    """Return one required string field of a source document."""
    value = mapping[key]
    if not isinstance(value, str):
        msg = f"source_document {key} must be a string."
        raise TypeError(msg)
    return value


__all__ = ["pricing_snapshot_from_payload", "pricing_snapshot_payload"]

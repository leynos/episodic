"""Decode persisted ``draft.generated`` payloads into draft cost facts.

The launcher writes provider, usage, and the selected immutable pricing
snapshot into each ``draft.generated`` event so a later failure, cancellation,
or recovery sweep can price the call without the in-memory result. This module
validates that payload without guesswork: missing legacy fields, malformed
usage details, or a present but corrupt snapshot return ``None`` so the caller
can count the draft as unledgered instead of repricing it from the current
catalogue.
"""

import collections.abc as cabc
import dataclasses as dc
import datetime as dt  # ruff: ignore[typing-only-standard-library-import] - dataclass annotations are evaluated at runtime.
import typing as typ

from episodic.cost._time import parse_instant
from episodic.cost.ports import UsageSource
from episodic.cost.pricing_snapshot import (
    PricedService,
    PricingSnapshot,
    PricingSubject,
)
from episodic.cost.pricing_snapshot_payload import pricing_snapshot_from_payload
from episodic.llm import LLMUsage, ProviderCallUsage


@dc.dataclass(frozen=True, slots=True)
class ParsedDraftCost:
    """Validated provider and usage facts decoded from one draft payload.

    Attributes
    ----------
    provider_name : str
        Provider that served the draft generation call.
    provider_operation : str
        Provider operation invoked for the draft.
    model : str
        Model that produced the draft.
    provider_response_id : str
        Provider response identifier for idempotency and diagnostics.
    usage : LLMUsage
        Normalized aggregate token usage.
    provider_call_usage : ProviderCallUsage | None
        Detailed provider usage when the event recorded it.
    pricing_snapshot : PricingSnapshot | None
        Immutable pricing snapshot embedded at event time, when the event
        recorded one. A present snapshot pins its own price without consulting
        the current catalogue.
    """

    provider_name: str
    provider_operation: str
    model: str
    provider_response_id: str
    usage: LLMUsage
    provider_call_usage: ProviderCallUsage | None
    pricing_snapshot: PricingSnapshot | None = None


@dc.dataclass(frozen=True, slots=True)
class _ProviderUsageFields:
    """Validated fields used to rebuild a persisted provider usage object."""

    usage_metrics: dict[str, int]
    usage_source: UsageSource
    usage_complete: bool
    started_at: dt.datetime | None
    latency_ms: int


type _RequiredFields = tuple[str, str, str, str, LLMUsage]


def parse_draft_cost_payload(
    payload: cabc.Mapping[str, object],
) -> ParsedDraftCost | None:
    """Decode costable fields from a ``draft.generated`` payload.

    Parameters
    ----------
    payload : collections.abc.Mapping[str, object]
        Decoded event payload.

    Returns
    -------
    ParsedDraftCost | None
        Validated fields, or ``None`` when required fields are missing or a
        provider usage object is malformed.
    """
    required = _required_fields(payload)
    if required is None:
        return None
    provider_name, provider_operation, model, provider_response_id, usage = required
    has_usage, provider_call_usage = _optional_provider_usage(
        payload,
        provider_response_id=provider_response_id,
    )
    if not has_usage:
        return None
    has_snapshot, pricing_snapshot = _embedded_pricing_snapshot(
        payload,
        subject=PricingSubject(
            service_kind=PricedService.LLM,
            provider_name=provider_name,
            model=model,
            operation=provider_operation,
        ),
    )
    if not has_snapshot:
        return None
    return ParsedDraftCost(
        provider_name=provider_name,
        provider_operation=provider_operation,
        model=model,
        provider_response_id=provider_response_id,
        usage=usage,
        provider_call_usage=provider_call_usage,
        pricing_snapshot=pricing_snapshot,
    )


def _embedded_pricing_snapshot(
    payload: cabc.Mapping[str, object],
    *,
    subject: PricingSubject,
) -> tuple[bool, PricingSnapshot | None]:
    """Decode the embedded snapshot, separating legacy absence from corruption.

    An event written without a snapshot predates snapshot embedding and may
    still resolve the catalogue at its captured instant. An event that carries
    the key but whose snapshot is malformed, fails its hash check, or prices a
    different subject must not fall back to the current catalogue, because that
    could silently reprice the draft; the caller treats it as unledgered
    instead.

    Returns
    -------
    tuple[bool, PricingSnapshot | None]
        Whether the event is decodable and, when present, the rebuilt
        snapshot. A legacy event returns ``(True, None)``; a corrupt or
        mispriced snapshot returns ``(False, None)``.
    """
    if "pricing_snapshot" not in payload:
        return True, None
    snapshot = pricing_snapshot_from_payload(payload.get("pricing_snapshot"))
    if snapshot is None or snapshot.subject != subject:
        return False, None
    return True, snapshot


def _required_fields(
    payload: cabc.Mapping[str, object],
) -> _RequiredFields | None:
    """Decode the legacy provider fields every costable draft carries."""
    keys = ("provider_name", "provider_operation", "model", "provider_response_id")
    texts = tuple(_non_empty_string(payload.get(key)) for key in keys)
    usage = _usage_from_payload(payload.get("usage"))
    if None in texts or usage is None:
        return None
    provider_name, provider_operation, model, provider_response_id = typ.cast(
        "tuple[str, str, str, str]",
        texts,
    )
    return provider_name, provider_operation, model, provider_response_id, usage


def _optional_provider_usage(
    payload: cabc.Mapping[str, object],
    *,
    provider_response_id: str,
) -> tuple[bool, ProviderCallUsage | None]:
    """Decode optional provider usage, distinguishing absent from malformed."""
    raw = payload.get("provider_call_usage")
    if raw is None:
        return True, None
    parsed = _provider_call_usage_from_payload(
        raw,
        provider_response_id=provider_response_id,
        finish_reason=payload.get("finish_reason"),
    )
    return parsed is not None, parsed


def _provider_call_usage_from_payload(
    value: object,
    *,
    provider_response_id: str,
    finish_reason: object,
) -> ProviderCallUsage | None:
    """Decode pricing usage details from a ``draft.generated`` event."""
    if not isinstance(value, cabc.Mapping):
        return None
    fields = _provider_usage_fields(
        typ.cast("cabc.Mapping[str, object]", value),
        finish_reason=finish_reason,
    )
    if fields is None:
        return None
    return ProviderCallUsage(
        usage_metrics=fields.usage_metrics,
        usage_source=fields.usage_source,
        usage_complete=fields.usage_complete,
        provider_response_id=provider_response_id,
        finish_reason=typ.cast("str | None", finish_reason),
        started_at=fields.started_at,
        latency_ms=fields.latency_ms,
    )


def _provider_usage_fields(
    mapping: cabc.Mapping[str, object],
    *,
    finish_reason: object,
) -> _ProviderUsageFields | None:
    """Validate one persisted provider usage mapping."""
    fields = _parse_usage_fields(mapping)
    if fields is None or not _is_optional_string(finish_reason):
        return None
    return fields


def _parse_usage_fields(
    mapping: cabc.Mapping[str, object],
) -> _ProviderUsageFields | None:
    """Parse the required fields of a persisted provider usage object."""
    usage_metrics = _usage_metrics_from_payload(mapping.get("usage_metrics"))
    usage_source = _usage_source_from_payload(mapping.get("usage_source"))
    usage_complete = mapping.get("usage_complete")
    started_at = mapping.get("started_at")
    latency_ms = _non_negative_int(mapping.get("latency_ms"))
    if usage_metrics is None or usage_source is None:
        return None
    if latency_ms is None or not isinstance(usage_complete, bool):
        return None
    try:
        parsed_started_at = _started_at_from_payload(started_at)
    except TypeError, ValueError:
        return None
    return _ProviderUsageFields(
        usage_metrics=usage_metrics,
        usage_source=usage_source,
        usage_complete=usage_complete,
        started_at=parsed_started_at,
        latency_ms=latency_ms,
    )


def _started_at_from_payload(value: object) -> dt.datetime | None:
    """Decode an optional ISO-8601 provider-call start instant."""
    if isinstance(value, str):
        return parse_instant(
            value,
            error_message="started_at must be timezone-aware.",
        )
    if value is not None:
        msg = "started_at must be an ISO-8601 string or null."
        raise TypeError(msg)
    return None


def _usage_metrics_from_payload(value: object) -> dict[str, int] | None:
    """Decode non-negative integer pricing metrics from one event value."""
    if not isinstance(value, cabc.Mapping):
        return None
    metrics: dict[str, int] = {}
    for key, raw in typ.cast("cabc.Mapping[object, object]", value).items():
        metric = _metric_entry(key, raw)
        if metric is None:
            return None
        name, amount = metric
        metrics[name] = amount
    return metrics


def _metric_entry(key: object, raw: object) -> tuple[str, int] | None:
    """Validate one usage metric key and non-negative integer value."""
    name = _non_empty_string(key)
    if name is None:
        return None
    amount = _non_negative_int(raw)
    if amount is None:
        return None
    return name, amount


def _usage_source_from_payload(value: object) -> UsageSource | None:
    """Decode a persisted usage source value."""
    if not isinstance(value, str):
        return None
    try:
        return UsageSource(value)
    except ValueError:
        return None


def _non_empty_string(value: object) -> str | None:
    """Return a non-empty string value, or ``None``."""
    return value if isinstance(value, str) and value else None


def _is_optional_string(value: object) -> bool:
    """Return whether a value is a string or absent."""
    return value is None or isinstance(value, str)


def _non_negative_int(value: object) -> int | None:
    """Return a non-negative integer value, or ``None``."""
    integer = _integer(value)
    if integer is None or integer < 0:
        return None
    return integer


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
    values = (
        _non_negative_int(mapping.get("input_tokens")),
        _non_negative_int(mapping.get("output_tokens")),
        _non_negative_int(mapping.get("total_tokens")),
    )
    if None in values:
        return None
    input_tokens, output_tokens, total_tokens = typ.cast(
        "tuple[int, int, int]",
        values,
    )
    return LLMUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
    )


__all__ = ["ParsedDraftCost", "parse_draft_cost_payload"]

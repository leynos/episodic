"""Server-owned creation-scope helpers for generation runs.

The scope is a typed domain value on :class:`~episodic.canonical.domain.GenerationRun`;
the SQL mapper is the only component that encodes it into, or decodes it from,
the run's configuration column. These helpers compute the accepted-input
fingerprint for each creation path and read the typed scope, so no application
or domain code parses a marker key.
"""

import decimal
import hashlib
import typing as typ

from episodic.canonical.domain import GenerationScope, GenerationScopeKind
from episodic.canonical.idempotency_service import canonical_json_bytes

if typ.TYPE_CHECKING:
    from episodic.canonical.domain import GenerationRun
    from episodic.canonical.domain_enums import JsonMapping

__all__ = [
    "GenerationScope",
    "GenerationScopeKind",
    "ingestion_request_fingerprint",
    "is_episode_regeneration_run",
    "json_values_equal",
    "request_fingerprint",
]


def _normalise_json_numbers(value: object) -> object:
    """Return JSON values with integral floats represented as integers."""
    match value:
        case dict():
            return {key: _normalise_json_numbers(item) for key, item in value.items()}
        case list():
            return [_normalise_json_numbers(item) for item in value]
        case float() if value.is_integer():
            # repr is the shortest round-trip decimal, so 1e23 normalizes to
            # the same integer JSONB stores rather than int(1e23)'s float
            # approximation.
            return int(decimal.Decimal(repr(value)))
        case _:
            return value


def json_values_equal(left: JsonMapping, right: JsonMapping) -> bool:
    """Return whether two JSON mappings have the same canonical meaning.

    Integral floats are normalized to integers before encoding, so a JSONB
    round trip that stores ``1e20`` as an integer still matches the float in
    the retried request. Booleans are left untouched, so ``true`` never
    equals ``1``.

    Returns
    -------
    bool
        Whether both mappings encode to the same canonical JSON bytes after
        number normalization.
    """
    normalised_left = typ.cast("JsonMapping", _normalise_json_numbers(left))
    normalised_right = typ.cast("JsonMapping", _normalise_json_numbers(right))
    return canonical_json_bytes(normalised_left) == canonical_json_bytes(
        normalised_right
    )


def is_episode_regeneration_run(run: GenerationRun) -> bool:
    """Return whether a stored run was created by episode regeneration."""
    scope = run.creation_scope
    return scope is not None and scope.kind is GenerationScopeKind.EPISODE_REGENERATION


def request_fingerprint(
    configuration: JsonMapping,
    budget_snapshot: JsonMapping,
) -> str:
    """Return the canonical fingerprint of a regeneration run's inputs.

    The digest is computed before persistence, so a JSONB round trip that
    normalizes a number cannot change the request's meaning on retry.

    Parameters
    ----------
    configuration
        Client-supplied run configuration.
    budget_snapshot
        Client-supplied budget hints.

    Returns
    -------
    str
        SHA-256 hex digest over the canonical JSON encoding.
    """
    return hashlib.sha256(
        canonical_json_bytes({
            "configuration": configuration,
            "budget_snapshot": budget_snapshot,
        })
    ).hexdigest()


def ingestion_request_fingerprint(
    configuration: JsonMapping,
    budget_snapshot: JsonMapping,
    *,
    skip_qa_rationale: str | None,
    quality_mode: str,
) -> str:
    """Return the canonical fingerprint of an ingestion run's inputs.

    Parameters
    ----------
    configuration
        Client-supplied run configuration.
    budget_snapshot
        Client-supplied budget hints.
    skip_qa_rationale
        Accepted no-QA rationale, if the request carried one.
    quality_mode
        Accepted quality-mode value.

    Returns
    -------
    str
        SHA-256 hex digest over the canonical JSON encoding.
    """
    return hashlib.sha256(
        canonical_json_bytes({
            "configuration": configuration,
            "budget_snapshot": budget_snapshot,
            "skip_qa_rationale": skip_qa_rationale,
            "quality_mode": quality_mode,
        })
    ).hexdigest()

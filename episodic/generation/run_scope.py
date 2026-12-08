"""Server-owned creation-scope helpers for generation runs.

The scope is a typed domain value on :class:`~episodic.canonical.domain.GenerationRun`;
the SQL mapper is the only component that encodes it into, or decodes it from,
the run's configuration column. These helpers compute the accepted-input
fingerprint for each creation path and read the typed scope, so no application
or domain code parses a marker key.
"""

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
    "request_fingerprint",
]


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

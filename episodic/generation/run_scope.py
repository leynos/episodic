"""Server-owned creation-scope metadata on a generation run.

The scope distinguishes an episode regeneration from an initial ingestion
creation, pins the target episode, and carries the accepted-input fingerprint.
It is encoded in the run's configuration for durability, but it is server-owned:
request bodies cannot supply it, clients never receive it, and provider prompts
never include it. ``GenerationScope`` is the typed domain view; the encoding
stays private to this module.
"""

import dataclasses as dc
import hashlib
import typing as typ
import uuid

from episodic.canonical.idempotency_service import canonical_json_bytes

if typ.TYPE_CHECKING:
    from episodic.canonical.domain import GenerationRun
    from episodic.canonical.domain_enums import JsonMapping

#: Server-owned configuration marker; never accepted from a request body.
SCOPE_MARKER_KEY = "_episodic_generation_scope"
_SCOPE_CREATION = "episode_regeneration"

__all__ = [
    "SCOPE_MARKER_KEY",
    "GenerationScope",
    "client_configuration",
    "configuration_with_scope",
    "is_episode_regeneration_run",
    "request_fingerprint",
    "scope_from_configuration",
    "stored_fingerprint",
]


@dc.dataclass(frozen=True, slots=True)
class GenerationScope:
    """Typed server-owned creation scope for one generation run."""

    episode_id: uuid.UUID
    fingerprint: str | None = None


def scope_from_configuration(configuration: JsonMapping) -> GenerationScope | None:
    """Return the typed creation scope, or ``None`` when no marker is present."""
    raw_marker = configuration.get(SCOPE_MARKER_KEY)
    if not isinstance(raw_marker, dict):
        return None
    marker = typ.cast("JsonMapping", raw_marker)
    if marker.get("creation") != _SCOPE_CREATION:
        return None
    raw_episode_id = marker.get("episode_id")
    if not isinstance(raw_episode_id, str):
        return None
    try:
        episode_id = uuid.UUID(raw_episode_id)
    except ValueError:
        return None
    raw_fingerprint = marker.get("fingerprint")
    fingerprint = raw_fingerprint if isinstance(raw_fingerprint, str) else None
    return GenerationScope(episode_id=episode_id, fingerprint=fingerprint)


def configuration_with_scope(
    configuration: JsonMapping,
    scope: GenerationScope,
) -> JsonMapping:
    """Return configuration carrying the encoded server-owned scope."""
    marker: JsonMapping = {
        "creation": _SCOPE_CREATION,
        "episode_id": str(scope.episode_id),
    }
    if scope.fingerprint is not None:
        marker["fingerprint"] = scope.fingerprint
    return {**configuration, SCOPE_MARKER_KEY: marker}


def is_episode_regeneration_run(run: GenerationRun) -> bool:
    """Return whether a stored run carries the episode-regeneration scope."""
    return scope_from_configuration(run.configuration) is not None


def request_fingerprint(
    configuration: JsonMapping,
    budget_snapshot: JsonMapping,
) -> str:
    """Return the canonical fingerprint of a run's accepted inputs.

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


def stored_fingerprint(configuration: JsonMapping) -> str | None:
    """Return the request fingerprint recorded in the scope, if any."""
    scope = scope_from_configuration(configuration)
    return None if scope is None else scope.fingerprint


def client_configuration(configuration: JsonMapping) -> JsonMapping:
    """Return run configuration without server-owned metadata."""
    return {
        key: value for key, value in configuration.items() if key != SCOPE_MARKER_KEY
    }


def _with_scope_marker(
    configuration: JsonMapping,
    episode_id: uuid.UUID,
    *,
    fingerprint: str,
) -> JsonMapping:
    """Return configuration carrying the server-owned scope and target."""
    return configuration_with_scope(
        configuration,
        GenerationScope(episode_id=episode_id, fingerprint=fingerprint),
    )

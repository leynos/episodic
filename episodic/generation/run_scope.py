"""Server-owned creation-scope metadata on a generation run.

The marker distinguishes an episode regeneration from an initial ingestion
creation and pins the target episode. It lives in the run's configuration for
durability, but it is server-owned: request bodies cannot supply it, clients
never receive it, and provider prompts never include it.
"""

import typing as typ

if typ.TYPE_CHECKING:
    import uuid

    from episodic.canonical.domain import GenerationRun
    from episodic.canonical.domain_enums import JsonMapping

#: Server-owned configuration marker; never accepted from a request body.
SCOPE_MARKER_KEY = "_episodic_generation_scope"
_SCOPE_CREATION = "episode_regeneration"

__all__ = [
    "SCOPE_MARKER_KEY",
    "client_configuration",
    "is_episode_regeneration_run",
]


def is_episode_regeneration_run(run: GenerationRun) -> bool:
    """Return whether a stored run carries the episode-regeneration marker."""
    return _scope_marker(run.configuration) is not None


def client_configuration(configuration: JsonMapping) -> JsonMapping:
    """Return run configuration without server-owned metadata."""
    return {
        key: value for key, value in configuration.items() if key != SCOPE_MARKER_KEY
    }


def _scope_marker(configuration: JsonMapping) -> JsonMapping | None:
    """Return the recognised creation-scope marker, if one is present."""
    raw_marker = configuration.get(SCOPE_MARKER_KEY)
    if not isinstance(raw_marker, dict):
        return None
    marker = typ.cast("JsonMapping", raw_marker)
    if marker.get("creation") != _SCOPE_CREATION:
        return None
    return marker


def _with_scope_marker(
    configuration: JsonMapping,
    episode_id: uuid.UUID,
) -> JsonMapping:
    """Return configuration carrying the server-owned scope and target."""
    return {
        **configuration,
        SCOPE_MARKER_KEY: {
            "creation": _SCOPE_CREATION,
            "episode_id": str(episode_id),
        },
    }

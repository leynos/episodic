"""Typed server-owned creation scope for a generation run.

The scope distinguishes an episode regeneration from an initial ingestion
creation, pins the target episode, and carries the accepted-input fingerprint.
It is a domain value, so no persistence layer or application service has to
parse a marker out of the run's configuration.
"""

import dataclasses as dc
import enum
import typing as typ

if typ.TYPE_CHECKING:
    import uuid

__all__ = ["GenerationScope", "GenerationScopeKind"]


class GenerationScopeKind(enum.StrEnum):
    """Which creation path produced a run."""

    EPISODE_REGENERATION = "episode_regeneration"
    INGESTION = "ingestion"


@dc.dataclass(frozen=True, slots=True)
class GenerationScope:
    """Typed server-owned creation scope for one generation run.

    Attributes
    ----------
    episode_id
        Episode the run was created to regenerate.
    fingerprint
        Canonical digest of the accepted client inputs, when recorded.
    kind
        Creation path that produced the run.
    """

    episode_id: uuid.UUID
    fingerprint: str | None = None
    kind: GenerationScopeKind = GenerationScopeKind.EPISODE_REGENERATION

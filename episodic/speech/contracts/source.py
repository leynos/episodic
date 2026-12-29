"""TEI-derived identity for a spoken turn.

The source names the exact script revision and turn that a speech request
renders. It carries identifiers and a whole-document hash only, never script
structure, because TEI remains the canonical script record.
"""

import dataclasses as dc
import uuid

from episodic.speech.contracts import _validation


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class TeiTurnSource:
    """Identifiers naming one speaker turn in a TEI script revision.

    Attributes
    ----------
    episode_id : uuid.UUID
        Identifier of the canonical episode.
    tei_revision : int
        Positive TEI revision number from 1 to 2,147,483,647.
    tei_content_hash : str
        Prefixed SHA-256 digest of the whole TEI document.
    segment_id : str | None
        Optional TEI segment identifier, without a leading ``#``.
    turn_id : str
        TEI ``xml:id`` of the spoken turn, without a leading ``#``.
    speaker_id : str | None
        TEI ``who`` display name, or ``None`` for a speakerless turn.
    """

    episode_id: uuid.UUID
    tei_revision: int
    tei_content_hash: str
    segment_id: str | None
    turn_id: str
    speaker_id: str | None

    def __post_init__(self) -> None:
        """Validate every identifier and digest at construction time."""
        if type(self.episode_id) is not uuid.UUID:
            msg = "episode_id must be a UUID."
            raise TypeError(msg)
        if (
            type(self.episode_id.int) is not int
            or type(self.episode_id.is_safe) is not uuid.SafeUUID
        ):
            msg = "episode_id must be a UUID."
            raise TypeError(msg)
        _validation.require_revision(self.tei_revision, "tei_revision")
        _validation.require_digest(self.tei_content_hash, "tei_content_hash")
        _validation.require_optional(
            self.segment_id,
            _require_optional_token,
            "segment_id",
        )
        _require_optional_token(self.turn_id, "turn_id")
        _validation.require_optional(
            self.speaker_id,
            _validation.require_label,
            "speaker_id",
        )


def _require_optional_token(value: object, field: str) -> None:
    """Require a token field value, rejecting a leading '#'."""
    _validation.require_token(value, field)
    if type(value) is str and value.startswith("#"):
        msg = f"{field} must not start with '#'."
        raise ValueError(msg)

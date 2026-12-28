"""Voice references accepted by a speech request.

A voice is one of three closed kinds: a voice in a vendor catalogue, a
revision-pinned managed voice profile, or a consented reference-audio clip.
"""

import dataclasses as dc

from episodic.speech.contracts import _validation


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class ProviderVoiceRef:
    """A voice identifier in a vendor's voice catalogue.

    Attributes
    ----------
    catalogue : str
        Identifier of the vendor namespace the voice identifier belongs to.
    voice_id : str
        Voice identifier within that catalogue.
    """

    catalogue: str
    voice_id: str

    def __post_init__(self) -> None:
        """Validate the catalogue identifier and voice identifier."""
        _validation.require_identifier(self.catalogue, "catalogue")
        _validation.require_label(self.voice_id, "voice_id")


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class ManagedVoiceProfileRef:
    """A revision-pinned managed voice profile.

    Attributes
    ----------
    profile_id : str
        Identifier of the managed voice profile.
    profile_revision : int
        Positive immutable revision from 1 to 2,147,483,647.
    """

    profile_id: str
    profile_revision: int

    def __post_init__(self) -> None:
        """Validate the profile identifier and revision."""
        _validation.require_token(self.profile_id, "profile_id")
        _validation.require_revision(self.profile_revision, "profile_revision")


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class ReferenceAudioVoiceRef:
    """A reference-audio voice clip with a consent record.

    Attributes
    ----------
    object_key : str
        Object-store key of the reference clip.
    content_hash : str
        Prefixed SHA-256 digest of the reference clip bytes.
    consent_record_id : str
        Identifier of the consent record covering the clip.
    """

    object_key: str
    content_hash: str
    consent_record_id: str

    def __post_init__(self) -> None:
        """Validate the clip reference and consent identifier."""
        _validation.require_content_address(
            object_key=self.object_key,
            content_hash=self.content_hash,
        )
        _validation.require_token(self.consent_record_id, "consent_record_id")


type VoiceReference = ProviderVoiceRef | ManagedVoiceProfileRef | ReferenceAudioVoiceRef


def _require_voice_reference(value: object, field: str = "voice") -> None:
    """Require *value* to be one of the voice reference kinds.

    Parameters
    ----------
    value : object
        Candidate voice reference.
    field : str, optional
        Field name to include in the error message.

    Raises
    ------
    TypeError
        If *value* is not a supported voice reference.
    """
    if type(value) not in {
        ProviderVoiceRef,
        ManagedVoiceProfileRef,
        ReferenceAudioVoiceRef,
    }:
        msg = f"{field} must be a voice reference."
        raise TypeError(msg)

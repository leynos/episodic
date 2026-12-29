"""Validation tests for the three voice reference kinds.

The tests check managed-profile, provider, and reference-audio voice
references, their identifier rules, and rejection of malformed values.
:mod:`speech_support` supplies the valid witnesses.
"""

import pytest

from episodic.speech.contracts import (
    ManagedVoiceProfileRef,
    ProviderVoiceRef,
    ReferenceAudioVoiceRef,
)
from tests import speech_support as support


def test_provider_voice_accepts_display_name() -> None:
    """A vendor voice identifier may contain capitals and spaces."""
    voice = ProviderVoiceRef(catalogue="inworld", voice_id="Ashley")

    assert voice.voice_id == "Ashley", (
        "A vendor voice identifier may contain capitals and spaces."
    )


def test_managed_voice_accepts_pinned_revision() -> None:
    """A managed voice profile carries a positive revision."""
    voice = support.make_managed_voice(revision=3)

    assert isinstance(voice, ManagedVoiceProfileRef), (
        "A managed voice profile carries a positive revision."
    )
    assert voice.profile_revision == 3, (
        "A managed voice profile carries a positive revision."
    )


def test_reference_audio_accepts_consented_clip() -> None:
    """A reference-audio clip names its key, hash, and consent record."""
    voice = ReferenceAudioVoiceRef(
        object_key="clips/ada.wav",
        content_hash=support.TEI_CONTENT_HASH,
        consent_record_id="consent-42",
    )

    assert voice.object_key == "clips/ada.wav", (
        "A reference-audio clip names its key, hash, and consent record."
    )


@pytest.mark.parametrize(
    ("builder", "changes", "field"),
    [
        (ProviderVoiceRef, {"catalogue": "Inworld"}, "catalogue"),
        (ProviderVoiceRef, {"catalogue": ""}, "catalogue"),
        (ProviderVoiceRef, {"catalogue": "a" * 65}, "catalogue"),
        (ProviderVoiceRef, {"voice_id": ""}, "voice_id"),
        (ProviderVoiceRef, {"voice_id": "Ashley "}, "voice_id"),
        (ProviderVoiceRef, {"voice_id": "A" * 256}, "voice_id"),
        (ProviderVoiceRef, {"voice_id": "Ash\ud800"}, "voice_id"),
        (ManagedVoiceProfileRef, {"profile_id": "pro file"}, "profile_id"),
        (ManagedVoiceProfileRef, {"profile_id": ""}, "profile_id"),
        (ManagedVoiceProfileRef, {"profile_revision": 0}, "profile_revision"),
        (
            ManagedVoiceProfileRef,
            {"profile_revision": 2_147_483_648},
            "profile_revision",
        ),
        (ManagedVoiceProfileRef, {"profile_revision": 10**5000}, "profile_revision"),
        (ManagedVoiceProfileRef, {"profile_revision": True}, "profile_revision"),
        (ReferenceAudioVoiceRef, {"object_key": "clips/a b.wav"}, "object_key"),
        (ReferenceAudioVoiceRef, {"object_key": "/clips/a.wav"}, "object_key"),
        (ReferenceAudioVoiceRef, {"object_key": "clips/../a.wav"}, "object_key"),
        (ReferenceAudioVoiceRef, {"object_key": "clips\\a.wav"}, "object_key"),
        (ReferenceAudioVoiceRef, {"content_hash": "ab" * 32}, "content_hash"),
        (ReferenceAudioVoiceRef, {"consent_record_id": ""}, "consent_record_id"),
        (ReferenceAudioVoiceRef, {"consent_record_id": "c 1"}, "consent_record_id"),
    ],
)
def test_voice_rejects_invalid_fields(
    builder: type,
    changes: dict[str, object],
    field: str,
) -> None:
    """Each invalid voice field is refused with the field named in the message."""
    valid: dict[str, object] = _valid_fields(builder)
    valid.update(changes)

    with pytest.raises((TypeError, ValueError), match=field):
        builder(**valid)


def _valid_fields(builder: type) -> dict[str, object]:
    """Return the unmodified field values for a voice builder."""
    if builder is ProviderVoiceRef:
        return {"catalogue": "inworld", "voice_id": "Ashley"}
    if builder is ManagedVoiceProfileRef:
        return {"profile_id": "narrator", "profile_revision": 1}
    return {
        "object_key": "clips/ada.wav",
        "content_hash": support.TEI_CONTENT_HASH,
        "consent_record_id": "consent-42",
    }

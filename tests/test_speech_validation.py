"""Tests for shared string rules and the provider-text repair helpers.

The tests check labels, tokens, identifiers, digests, object keys, bounded
integers, and the provider-text repair and token-usage helpers.
:mod:`speech_support` supplies the valid witnesses.
"""

import pytest

from episodic.cost.primitives import IdempotencyKey
from episodic.speech.contracts import (
    AudioCodec,
    AudioContainer,
    AudioFormat,
    ManagedVoiceProfileRef,
    ProviderVoiceRef,
    ReferenceAudioVoiceRef,
    repair_provider_text,
    usable_provider_token,
)
from tests import speech_support as support

_REPLACEMENT = "�"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("plain text", "plain text"),
        ("line1\nline2\tend\r", "line1\nline2\tend\r"),
        ("café", "café"),
        ("a\x00b", f"a{_REPLACEMENT}b"),
        ("\x1b[0m", f"{_REPLACEMENT}[0m"),
        ("a\ud800b", f"a{_REPLACEMENT}b"),
        ("ok\ud800\n", f"ok{_REPLACEMENT}\n"),
    ],
)
def test_repair_provider_text_replaces_only_forbidden_code_points(
    raw: str,
    expected: str,
) -> None:
    """Only code points script text forbids are replaced by U+FFFD."""
    assert repair_provider_text(raw) == expected, (
        "Only code points script text forbids are replaced by U+FFFD."
    )


def test_repair_provider_text_is_idempotent() -> None:
    """Repairing an already repaired string changes nothing."""
    repaired = repair_provider_text("bad\x00\ud800text")

    assert repair_provider_text(repaired) == repaired, (
        "Repairing an already repaired string changes nothing."
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("req-123", "req-123"),
        ("  req-123  ", "req-123"),
        ("not a token", None),
        ("", None),
        ("   ", None),
        (None, None),
        (123, None),
        ("\ud800", None),
        ("a\nb", None),
        ("x" * 256, None),
    ],
)
def test_usable_provider_token_returns_token_or_none(
    raw: object,
    expected: str | None,
) -> None:
    """A usable token is stripped; anything else yields None without raising."""
    assert usable_provider_token(raw) == expected, (
        "A usable token is stripped; anything else yields None without raising."
    )


def test_label_length_boundary() -> None:
    """A label accepts 255 code points and rejects 256."""
    assert ProviderVoiceRef(catalogue="inworld", voice_id="A" * 255).voice_id, (
        "A label accepts 255 code points and rejects 256."
    )
    with pytest.raises(ValueError, match="voice_id"):
        ProviderVoiceRef(catalogue="inworld", voice_id="A" * 256)


def test_token_rejects_trailing_newline() -> None:
    """A trailing newline is rejected by the token rule."""
    with pytest.raises(ValueError, match="profile_id"):
        ManagedVoiceProfileRef(profile_id="narrator\n", profile_revision=1)


def test_object_key_boundaries() -> None:
    """The speech object key rejects spaces and lengths above 512."""
    with pytest.raises(ValueError, match="object_key"):
        ReferenceAudioVoiceRef(
            object_key="clips/a b.wav",
            content_hash=support.TEI_CONTENT_HASH,
            consent_record_id="consent-42",
        )
    valid = ReferenceAudioVoiceRef(
        object_key="a" * 512,
        content_hash=support.TEI_CONTENT_HASH,
        consent_record_id="consent-42",
    )
    assert len(valid.object_key) == 512, (
        "The speech object key rejects spaces and lengths above 512."
    )
    with pytest.raises(ValueError, match="object_key"):
        ReferenceAudioVoiceRef(
            object_key="a" * 513,
            content_hash=support.TEI_CONTENT_HASH,
            consent_record_id="consent-42",
        )


def test_identifier_length_boundary() -> None:
    """An identifier accepts 64 code points and rejects 65."""
    assert ProviderVoiceRef(catalogue="a" * 64, voice_id="Ashley").catalogue, (
        "An identifier accepts 64 code points and rejects 65."
    )
    with pytest.raises(ValueError, match="catalogue"):
        ProviderVoiceRef(catalogue="a" * 65, voice_id="Ashley")


def test_attempt_boundary() -> None:
    """An attempt accepts 9,999 and rejects 10,000."""
    assert support.replace_request(attempt=9_999).attempt == 9_999, (
        "An attempt accepts 9,999 and rejects 10,000."
    )
    with pytest.raises(ValueError, match="attempt"):
        support.replace_request(attempt=10_000)


def test_audio_container_codec_members() -> None:
    """The container and codec enumerations expose their wire values."""
    assert AudioContainer.WAV.value == "wav", (
        "The container and codec enumerations expose their wire values."
    )
    assert AudioCodec.PCM_S16LE.value == "pcm_s16le", (
        "The container and codec enumerations expose their wire values."
    )
    assert (
        AudioFormat(
            container=AudioContainer.RAW,
            codec=AudioCodec.PCM_S16LE,
            sample_rate_hz=16_000,
            channel_count=1,
        ).sample_rate_hz
        == 16_000
    ), "The container and codec enumerations expose their wire values."


def test_idempotency_key_is_accepted_as_newtype_value() -> None:
    """A valid newtype-wrapped key passes request validation."""
    request = support.replace_request(idempotency_key=IdempotencyKey("call-1"))

    assert request.idempotency_key == "call-1", (
        "A valid newtype-wrapped key passes request validation."
    )

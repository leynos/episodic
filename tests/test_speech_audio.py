"""Validation tests for audio formats and container-codec pairs.

The tests check accepted containers, codecs, sample rates, channel counts, and
bit rates, and the rejection of mismatched container-codec pairs and invalid
field values. :mod:`speech_support` supplies the valid witnesses.
"""

import pytest

from episodic.speech.contracts import (
    AudioCodec,
    AudioContainer,
    AudioFormat,
)
from tests import speech_support as support


@pytest.mark.parametrize(
    ("container", "codec"),
    [
        (AudioContainer.WAV, AudioCodec.PCM_S16LE),
        (AudioContainer.RAW, AudioCodec.PCM_S16LE),
        (AudioContainer.MP3, AudioCodec.MP3),
    ],
)
def test_valid_container_codec_pairs(
    container: AudioContainer,
    codec: AudioCodec,
) -> None:
    """Each supported container-codec pair constructs."""
    audio_format = AudioFormat(
        container=container,
        codec=codec,
        sample_rate_hz=48_000,
        channel_count=1,
    )

    assert audio_format.container is container, (
        "Each supported container-codec pair constructs."
    )
    assert audio_format.codec is codec, (
        "Each supported container-codec pair constructs."
    )


def test_mp3_accepts_optional_bit_rate() -> None:
    """MP3 accepts an in-range bit rate and also no bit rate."""
    with_rate = AudioFormat(
        container=AudioContainer.MP3,
        codec=AudioCodec.MP3,
        sample_rate_hz=44_100,
        channel_count=2,
        bit_rate_bps=128_000,
    )
    without_rate = support.make_audio_format()

    assert with_rate.bit_rate_bps == 128_000, (
        "MP3 accepts an in-range bit rate and also no bit rate."
    )
    assert without_rate.bit_rate_bps is None, (
        "MP3 accepts an in-range bit rate and also no bit rate."
    )


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"container": AudioContainer.WAV, "codec": AudioCodec.MP3}, "codec"),
        ({"container": AudioContainer.MP3, "codec": AudioCodec.PCM_S16LE}, "codec"),
        ({"container": AudioContainer.RAW, "codec": AudioCodec.MP3}, "codec"),
        ({"container": "wav"}, "container"),
        ({"codec": "pcm_s16le"}, "codec"),
        ({"sample_rate_hz": 7_999}, "sample_rate_hz"),
        ({"sample_rate_hz": 192_001}, "sample_rate_hz"),
        ({"sample_rate_hz": True}, "sample_rate_hz"),
        ({"channel_count": 0}, "channel_count"),
        ({"channel_count": 3}, "channel_count"),
        ({"channel_count": True}, "channel_count"),
        ({"bit_rate_bps": 128_000}, "bit_rate_bps"),
    ],
)
def test_audio_format_rejects_invalid_fields(
    changes: dict[str, object],
    field: str,
) -> None:
    """Invalid format fields are refused with the field named in the message."""
    with pytest.raises((TypeError, ValueError), match=field):
        support.replace_audio_format(**changes)


@pytest.mark.parametrize("bit_rate", [7_999, 512_001, True])
def test_mp3_rejects_out_of_range_bit_rate(bit_rate: int) -> None:
    """An MP3 bit rate outside the supported range is refused."""
    with pytest.raises(ValueError, match="bit_rate_bps"):
        AudioFormat(
            container=AudioContainer.MP3,
            codec=AudioCodec.MP3,
            sample_rate_hz=44_100,
            channel_count=1,
            bit_rate_bps=bit_rate,
        )

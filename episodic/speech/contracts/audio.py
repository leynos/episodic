"""Audio format values for speech synthesis output.

Container and codec are separate fields because both WAV-wrapped PCM and
headerless PCM occur, and lossy output is commonly MP3.
"""

import dataclasses as dc
import enum

from episodic.speech.contracts import _validation


class AudioContainer(enum.StrEnum):
    """Supported audio container formats."""

    WAV = "wav"
    MP3 = "mp3"
    RAW = "raw"


class AudioCodec(enum.StrEnum):
    """Supported audio codecs."""

    PCM_S16LE = "pcm_s16le"
    MP3 = "mp3"


_VALID_CODECS: dict[AudioContainer, frozenset[AudioCodec]] = {
    AudioContainer.WAV: frozenset({AudioCodec.PCM_S16LE}),
    AudioContainer.RAW: frozenset({AudioCodec.PCM_S16LE}),
    AudioContainer.MP3: frozenset({AudioCodec.MP3}),
}


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class AudioFormat:
    """Desired output audio format.

    Attributes
    ----------
    container : AudioContainer
        Output container.
    codec : AudioCodec
        Output codec, which must be valid for *container*.
    sample_rate_hz : int
        Sample rate from 8,000 to 192,000 hertz.
    channel_count : int
        Channel count, either 1 or 2.
    bit_rate_bps : int | None
        Optional bit rate from 8,000 to 512,000 bits per second; valid only
        for MP3 output.
    """

    container: AudioContainer
    codec: AudioCodec
    sample_rate_hz: int
    channel_count: int
    bit_rate_bps: int | None = None

    def __post_init__(self) -> None:
        """Validate the container-codec pair, rate, channels, and bit rate."""
        _validation.require_instance(self.container, AudioContainer, "container")
        _validation.require_instance(self.codec, AudioCodec, "codec")
        if self.codec not in _VALID_CODECS[self.container]:
            msg = "codec must be a valid combination with container."
            raise ValueError(msg)
        _validation.require_bounded_int(
            self.sample_rate_hz,
            "sample_rate_hz",
            minimum=8_000,
            maximum=192_000,
        )
        _validation.require_bounded_int(
            self.channel_count,
            "channel_count",
            minimum=1,
            maximum=2,
        )
        if self.bit_rate_bps is not None:
            if self.container is not AudioContainer.MP3:
                msg = "bit_rate_bps is only valid for mp3 output."
                raise ValueError(msg)
            _validation.require_bounded_int(
                self.bit_rate_bps,
                "bit_rate_bps",
                minimum=8_000,
                maximum=512_000,
            )

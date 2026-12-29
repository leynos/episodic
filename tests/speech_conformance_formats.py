"""Audio-format mismatches that isolate one non-container format field.

The cases vary sample rate, channel count, codec, or bit rate while keeping the
container fixed, so conformance tests can distinguish an allowed substitution
from a forbidden one. :mod:`test_speech_conformance` and
:mod:`speech_conformance_cases` import these format witnesses.
"""

import collections.abc as cabc
import copy
import dataclasses as dc

from episodic.speech.contracts import (
    AudioCodec,
    AudioContainer,
    AudioFormat,
    FormatSubstitution,
    SpeechResult,
    SpeechSubmission,
)
from tests import speech_support as support

WAV_MONO_48K = AudioFormat(
    container=AudioContainer.WAV,
    codec=AudioCodec.PCM_S16LE,
    sample_rate_hz=48_000,
    channel_count=1,
)
_WAV_MONO_44K = AudioFormat(
    container=AudioContainer.WAV,
    codec=AudioCodec.PCM_S16LE,
    sample_rate_hz=44_100,
    channel_count=1,
)
_WAV_STEREO_48K = AudioFormat(
    container=AudioContainer.WAV,
    codec=AudioCodec.PCM_S16LE,
    sample_rate_hz=48_000,
    channel_count=2,
)
_RAW_MONO_48K = AudioFormat(
    container=AudioContainer.RAW,
    codec=AudioCodec.PCM_S16LE,
    sample_rate_hz=48_000,
    channel_count=1,
)
# Valid AudioFormat construction rejects a WAV/MP3 pair, so mutate a copy to
# isolate the codec comparison from the container comparison.
WAV_MONO_48K_MP3_CODEC = copy.copy(WAV_MONO_48K)
object.__setattr__(WAV_MONO_48K_MP3_CODEC, "codec", AudioCodec.MP3)
MP3_MONO_48K = AudioFormat(
    container=AudioContainer.MP3,
    codec=AudioCodec.MP3,
    sample_rate_hz=48_000,
    channel_count=1,
)
_MP3_MONO_48K_128K = AudioFormat(
    container=AudioContainer.MP3,
    codec=AudioCodec.MP3,
    sample_rate_hz=48_000,
    channel_count=1,
    bit_rate_bps=128_000,
)
_MP3_MONO_48K_192K = AudioFormat(
    container=AudioContainer.MP3,
    codec=AudioCodec.MP3,
    sample_rate_hz=48_000,
    channel_count=1,
    bit_rate_bps=192_000,
)

CONTAINER_MISMATCH = (WAV_MONO_48K, _RAW_MONO_48K)
CODEC_MISMATCH = (WAV_MONO_48K, WAV_MONO_48K_MP3_CODEC)
SAMPLE_RATE_MISMATCH = (WAV_MONO_48K, _WAV_MONO_44K)
CHANNEL_COUNT_MISMATCH = (WAV_MONO_48K, _WAV_STEREO_48K)
BIT_RATE_MISMATCH = (_MP3_MONO_48K_128K, _MP3_MONO_48K_192K)
FORMAT_MISMATCHES = (
    CONTAINER_MISMATCH,
    CODEC_MISMATCH,
    SAMPLE_RATE_MISMATCH,
    CHANNEL_COUNT_MISMATCH,
    BIT_RATE_MISMATCH,
)
REQUESTED_BIT_RATE_ANY = (MP3_MONO_48K, _MP3_MONO_48K_128K)

type MutationCase = tuple[SpeechSubmission, SpeechResult, None]
type MutationFactory = cabc.Callable[[SpeechSubmission], MutationCase]


def allowed_mismatch_factories() -> cabc.Iterator[tuple[str, MutationFactory]]:
    """Yield (match name, factory) pairs for allowed format mismatches."""
    for match, mismatch in _ALLOWED_FORMAT_MATCHES:
        yield match, _allowed_factory(match, mismatch)


def _allowed_factory(
    match: str,
    mismatch: tuple[AudioFormat, AudioFormat],
) -> MutationFactory:
    """Return an allowed-substitution mutation factory for *mismatch*."""

    def factory(base: SpeechSubmission) -> MutationCase:
        """Return one allowed substitution differing in one format field."""
        submission, result = allowed_format_pair(base, *mismatch)
        return submission, result, None

    factory.__name__ = f"_allowed_{match}_substitution"
    return factory


_ALLOWED_FORMAT_MATCHES = (
    ("container", CONTAINER_MISMATCH),
    ("codec", CODEC_MISMATCH),
    ("sample-rate", SAMPLE_RATE_MISMATCH),
    ("channel-count", CHANNEL_COUNT_MISMATCH),
    ("bit-rate", BIT_RATE_MISMATCH),
)


def forbidden_format_pair(
    requested: AudioFormat,
    actual: AudioFormat,
) -> tuple[SpeechSubmission, SpeechResult]:
    """Return a submission and forbidden-substitution result pair."""
    submission = support.make_changed_submission(
        output=dc.replace(support.make_output(), audio_format=requested),
    )
    result = support.make_result(submission)
    return submission, dc.replace(
        result,
        artefact=dc.replace(result.artefact, audio_format=actual),
    )


def allowed_format_pair(
    clean: SpeechSubmission,
    requested: AudioFormat,
    actual: AudioFormat,
) -> tuple[SpeechSubmission, SpeechResult]:
    """Return an allowed-substitution submission and result pair."""
    submission = dc.replace(
        clean,
        output=dc.replace(
            clean.output,
            audio_format=requested,
            substitution=FormatSubstitution.ALLOWED,
        ),
    )
    result = support.make_result(submission)
    return submission, dc.replace(
        result,
        artefact=dc.replace(result.artefact, audio_format=actual),
    )

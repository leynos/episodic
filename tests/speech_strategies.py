"""Hypothesis strategies for valid speech contract values.

The strategies generate well-formed requests, submissions, sources, voices, and
preferences that property tests feed into validators and digest functions.
:mod:`test_speech_submission`, :mod:`test_speech_request`,
:mod:`test_speech_language_properties`, :mod:`test_speech_artefact_key`,
:mod:`test_speech_validation_properties`, :mod:`test_speech_digest_properties`,
and :mod:`test_speech_conformance_properties` import it.
"""

import string

from hypothesis import strategies as st

from episodic.cost.primitives import IdempotencyKey
from episodic.speech.contracts import (
    AudioCodec,
    AudioContainer,
    AudioFormat,
    FormatSubstitution,
    LanguageHint,
    ManagedVoiceProfileRef,
    OutputPreferences,
    ProviderVoiceRef,
    ReferenceAudioVoiceRef,
    SpeechExecutionMode,
    SpeechRequest,
    SpeechSubmission,
    TeiTurnSource,
    TextNormalizationPolicy,
    TimingRequirement,
    VerbatimRequirement,
    VoiceReference,
    speech_submission,
)

_PRINTABLE_NO_SPACE = "".join(chr(code) for code in range(0x21, 0x7F))
_TOKENS = st.text(alphabet=_PRINTABLE_NO_SPACE, min_size=1, max_size=32)
_IDENTIFIERS = st.from_regex(r"[a-z][a-z0-9_]{0,15}", fullmatch=True)
_ASSET_TOKENS = _TOKENS.filter(lambda value: not value.startswith("#"))
_WORDS = st.from_regex(r"[A-Za-z0-9][A-Za-z0-9_-]{0,11}", fullmatch=True)
_LABELS = st.lists(_WORDS, min_size=1, max_size=3).map(" ".join)
_DIGESTS = st.from_regex(r"sha256:[0-9a-f]{64}", fullmatch=True)
_OBJECT_KEYS = st.builds(lambda name: f"clips/{name}", _IDENTIFIERS)

_SAMPLE_RATES = st.integers(8_000, 192_000)
_CHANNELS = st.integers(1, 2)
_BIT_RATES = st.integers(8_000, 512_000)

_SCRIPT_ALPHABET = st.characters(blacklist_categories=("Cc", "Cs"))
_ARBITRARY_ALPHABET = st.characters(blacklist_categories=("Cs",))
_SURROGATES = st.characters(whitelist_categories=("Cs",))


def request_texts() -> st.SearchStrategy[str]:
    """Generate non-blank script text within the request text limits."""
    pieces = st.tuples(
        st.text(alphabet=_SCRIPT_ALPHABET, max_size=20),
        st.sampled_from("abcXYZ019"),
        st.text(alphabet=_SCRIPT_ALPHABET, max_size=20),
    )
    return pieces.map(_join_parts)


def arbitrary_texts() -> st.SearchStrategy[str]:
    """Generate arbitrary Unicode text, including lone surrogates."""
    plain = st.text(alphabet=_ARBITRARY_ALPHABET, max_size=12)
    with_surrogate = st.tuples(
        st.text(alphabet=_ARBITRARY_ALPHABET, max_size=6),
        _SURROGATES,
        st.text(alphabet=_ARBITRARY_ALPHABET, max_size=6),
    ).map(_join_parts)
    return st.one_of(plain, with_surrogate)


def texts_with_surrogates() -> st.SearchStrategy[str]:
    """Generate text that always contains at least one lone surrogate."""
    return st.tuples(
        st.text(alphabet=_ARBITRARY_ALPHABET, max_size=6),
        _SURROGATES,
        st.text(alphabet=_ARBITRARY_ALPHABET, max_size=6),
    ).map(_join_parts)


def _letters(min_size: int, max_size: int) -> st.SearchStrategy[str]:
    """Generate ASCII letters of a bounded length."""
    return st.text(
        alphabet=string.ascii_letters,
        min_size=min_size,
        max_size=max_size,
    )


def language_tags() -> st.SearchStrategy[str]:
    """Generate BCP 47 tags of the supported language[-Script][-REGION] form."""
    parts = st.tuples(
        _letters(2, 3),
        st.one_of(st.none(), _letters(4, 4)),
        st.one_of(
            st.none(),
            _letters(2, 2),
            st.text(alphabet=string.digits, min_size=3, max_size=3),
        ),
    )
    return parts.map(lambda triple: "-".join(part for part in triple if part))


def language_hints() -> st.SearchStrategy[LanguageHint]:
    """Generate canonicalized language hints with optional accents."""
    return st.builds(
        LanguageHint,
        text_language=language_tags(),
        accent=st.one_of(st.none(), language_tags()),
    )


def _pcm_format(container: AudioContainer, rates: tuple[int, int]) -> AudioFormat:
    """Build a PCM audio format for *container*."""
    return AudioFormat(
        container=container,
        codec=AudioCodec.PCM_S16LE,
        sample_rate_hz=rates[0],
        channel_count=rates[1],
    )


def _mp3_format(values: tuple[int, int, int | None]) -> AudioFormat:
    """Build an MP3 audio format with an optional bit rate."""
    return AudioFormat(
        container=AudioContainer.MP3,
        codec=AudioCodec.MP3,
        sample_rate_hz=values[0],
        channel_count=values[1],
        bit_rate_bps=values[2],
    )


def audio_formats() -> st.SearchStrategy[AudioFormat]:
    """Generate audio formats across every valid container-codec pair."""
    rates = st.tuples(_SAMPLE_RATES, _CHANNELS)
    wav = rates.map(lambda pair: _pcm_format(AudioContainer.WAV, pair))
    raw = rates.map(lambda pair: _pcm_format(AudioContainer.RAW, pair))
    mp3_values = st.tuples(
        _SAMPLE_RATES,
        _CHANNELS,
        st.one_of(st.none(), _BIT_RATES),
    )
    return st.one_of(wav, raw, mp3_values.map(_mp3_format))


def voices() -> st.SearchStrategy[VoiceReference]:
    """Generate one of the three voice reference kinds."""
    return st.one_of(
        st.builds(
            ProviderVoiceRef,
            catalogue=_IDENTIFIERS,
            voice_id=_LABELS,
        ),
        st.builds(
            ManagedVoiceProfileRef,
            profile_id=_TOKENS,
            profile_revision=st.integers(1, 20),
        ),
        st.builds(
            ReferenceAudioVoiceRef,
            object_key=_OBJECT_KEYS,
            content_hash=_DIGESTS,
            consent_record_id=_TOKENS,
        ),
    )


def sources() -> st.SearchStrategy[TeiTurnSource]:
    """Generate TEI turn sources, including optional fields."""
    return st.builds(
        TeiTurnSource,
        episode_id=st.uuids(),
        tei_revision=st.integers(1, 10_000),
        tei_content_hash=_DIGESTS,
        segment_id=st.one_of(st.none(), _ASSET_TOKENS),
        turn_id=_ASSET_TOKENS,
        speaker_id=st.one_of(st.none(), _LABELS),
    )


def outputs() -> st.SearchStrategy[OutputPreferences]:
    """Generate output preferences across every preference enumeration."""
    return st.builds(
        OutputPreferences,
        audio_format=audio_formats(),
        substitution=st.sampled_from(FormatSubstitution),
        word_timings=st.sampled_from(TimingRequirement),
    )


def idempotency_keys() -> st.SearchStrategy[IdempotencyKey]:
    """Generate valid idempotency keys."""
    return _TOKENS.map(IdempotencyKey)


def requests() -> st.SearchStrategy[SpeechRequest]:
    """Generate valid speech requests across all field variants."""
    return st.builds(
        SpeechRequest,
        source=sources(),
        text=request_texts(),
        voice=voices(),
        output=outputs(),
        execution_mode=st.sampled_from(SpeechExecutionMode),
        text_normalization=st.sampled_from(TextNormalizationPolicy),
        verbatim=st.sampled_from(VerbatimRequirement),
        idempotency_key=idempotency_keys(),
        attempt=st.integers(0, 9_999),
        language=st.one_of(st.none(), language_hints()),
    )


def submissions() -> st.SearchStrategy[SpeechSubmission]:
    """Generate speech submissions derived from valid requests."""
    return requests().map(speech_submission)


_SURROGATE_MIN = 0xD800
_SURROGATE_MAX = 0xDFFF


def _join_parts(parts: tuple[str, ...]) -> str:
    """Join generated text fragments into one string."""
    return "".join(parts)


def _has_surrogate(text: str) -> bool:
    """Return whether *text* contains a lone surrogate code point."""
    return any(_SURROGATE_MIN <= ord(char) <= _SURROGATE_MAX for char in text)


def valid_surrogate_inputs() -> st.SearchStrategy[tuple[str, bool]]:
    """Generate arbitrary text and whether it contains a lone surrogate."""
    return arbitrary_texts().map(_tag_with_surrogate)


def _tag_with_surrogate(text: str) -> tuple[str, bool]:
    """Pair *text* with whether it contains a lone surrogate."""
    return (text, _has_surrogate(text))


def attempts() -> st.SearchStrategy[int]:
    """Generate valid attempt numbers."""
    return st.integers(0, 9_999)

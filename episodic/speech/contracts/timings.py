"""Transcript and word-timing values for speech synthesis results.

Timings use integer milliseconds and state which text they tokenize. Word order
and range are judged by the conformance policy, not at construction, so a paid
render with slightly untidy timings survives to be recorded.
"""

import dataclasses as dc
import enum

from episodic.speech.contracts import _validation

_MAX_WORD_COUNT = 50_000


class TranscriptVerification(enum.StrEnum):
    """Whether the provider transcript was compared with the request text."""

    NOT_CHECKED = "not_checked"
    MATCHED = "matched"
    DRIFTED = "drifted"


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class Transcript:
    """Transcript text returned by the provider, when one was obtained.

    Attributes
    ----------
    text : str
        Script-safe transcript text, excluded from ``repr``.
    verification : TranscriptVerification
        The adapter's attestation of transcript comparison.
    """

    text: str = dc.field(repr=False)
    verification: TranscriptVerification

    def __post_init__(self) -> None:
        """Validate transcript length, safety, and verification state."""
        _validation.require_script_text(
            self.text,
            "text",
            min_length=0,
            max_length=400_000,
        )
        _validation.require_instance(
            self.verification,
            TranscriptVerification,
            "verification",
        )


class TimingBasis(enum.StrEnum):
    """Which text the word timings tokenize."""

    REQUEST_TEXT = "request_text"
    NORMALIZED_TEXT = "normalized_text"


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class WordTiming:
    """One word and its millisecond span.

    Attributes
    ----------
    text : str
        Script-safe word text, excluded from ``repr``.
    start_ms : int
        Non-negative start offset in milliseconds.
    end_ms : int
        Non-negative end offset in milliseconds.
    """

    text: str = dc.field(repr=False)
    start_ms: int
    end_ms: int

    def __post_init__(self) -> None:
        """Validate word text and non-negative offsets."""
        _validation.require_provider_text(
            self.text,
            "text",
            max_length=1_000,
        )
        _validation.require_non_negative_int(self.start_ms, "start_ms")
        _validation.require_non_negative_int(self.end_ms, "end_ms")


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class WordTimings:
    """Ordered word timings with the text they tokenize.

    Attributes
    ----------
    basis : TimingBasis
        Whether the words tokenize the request or normalized text.
    words : tuple[WordTiming, ...]
        One to fifty thousand word timings.
    """

    basis: TimingBasis
    words: tuple[WordTiming, ...]

    def __post_init__(self) -> None:
        """Validate basis, collection type, count, and members."""
        _validation.require_instance(self.basis, TimingBasis, "basis")
        if not isinstance(self.words, tuple):
            msg = "words must be a tuple."
            raise TypeError(msg)
        if not 1 <= len(self.words) <= _MAX_WORD_COUNT:
            msg = "words must contain 1 to 50000 entries."
            raise ValueError(msg)
        for word in self.words:
            _validation.require_instance(word, WordTiming, "words")

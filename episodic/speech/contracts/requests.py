"""Speech request values and their request-side enumerations.

A request names the TEI turn to speak, its text, the voice, the output
preferences, the execution mode, the text, normalization and verbatim
requirements, and the idempotency key and attempt of the logical call.
"""

import dataclasses as dc
import enum
import typing as typ

from episodic.cost.primitives import IdempotencyKey  # ruff: ignore[typing-only-first-party-import]  # Dataclass annotations are evaluated at runtime.
from episodic.speech.contracts import _validation, voices
from episodic.speech.contracts.audio import AudioFormat
from episodic.speech.contracts.language import LanguageHint
from episodic.speech.contracts.source import TeiTurnSource
from episodic.speech.contracts.voices import VoiceReference  # ruff: ignore[typing-only-first-party-import]  # Dataclass annotations are evaluated at runtime.


class SpeechExecutionMode(enum.StrEnum):
    """How a speech adapter may execute a synthesis request."""

    BLOCKING = "blocking"
    QUEUED = "queued"
    STREAMING = "streaming"
    WEBHOOK_RESUMED = "webhook_resumed"


class TextNormalizationPolicy(enum.StrEnum):
    """Whether the provider may normalize the request text."""

    AUTOMATIC = "automatic"
    ENABLED = "enabled"
    DISABLED = "disabled"


class VerbatimRequirement(enum.StrEnum):
    """How closely the spoken audio must follow the script text."""

    BEST_EFFORT = "best_effort"
    VERBATIM = "verbatim"
    VERBATIM_VERIFIED = "verbatim_verified"


class FormatSubstitution(enum.StrEnum):
    """Whether an adapter may substitute a different output format."""

    ALLOWED = "allowed"
    FORBIDDEN = "forbidden"


class TimingRequirement(enum.StrEnum):
    """How strongly word timings are required."""

    NONE = "none"
    PREFERRED = "preferred"
    REQUIRED = "required"


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class OutputPreferences:
    """Audio output preferences for a speech request.

    Attributes
    ----------
    audio_format : AudioFormat
        Requested output format.
    substitution : FormatSubstitution
        Whether format substitution is allowed.
    word_timings : TimingRequirement
        How strongly word timings are required.
    """

    audio_format: AudioFormat
    substitution: FormatSubstitution
    word_timings: TimingRequirement

    def __post_init__(self) -> None:
        """Validate the format and preference enumerations."""
        _validation.require_instance(self.audio_format, AudioFormat, "audio_format")
        _validation.require_instance(
            self.substitution,
            FormatSubstitution,
            "substitution",
        )
        _validation.require_instance(
            self.word_timings,
            TimingRequirement,
            "word_timings",
        )


class _CommonSpeechFields(typ.Protocol):
    """Attribute surface shared by a request and its text-free submission."""

    @property
    def source(self) -> TeiTurnSource:
        """The TEI turn source."""
        ...

    @property
    def voice(self) -> VoiceReference:
        """The voice reference."""
        ...

    @property
    def output(self) -> OutputPreferences:
        """The output preferences."""
        ...

    @property
    def execution_mode(self) -> SpeechExecutionMode:
        """The execution mode."""
        ...

    @property
    def text_normalization(self) -> TextNormalizationPolicy:
        """The text normalization policy."""
        ...

    @property
    def verbatim(self) -> VerbatimRequirement:
        """The verbatim requirement."""
        ...

    @property
    def idempotency_key(self) -> IdempotencyKey:
        """The idempotency key."""
        ...

    @property
    def attempt(self) -> int:
        """The attempt number."""
        ...

    @property
    def language(self) -> LanguageHint | None:
        """The optional language hint."""
        ...


def _validate_common_fields(value: _CommonSpeechFields) -> None:
    """Validate the fields shared by a request and a submission."""
    _validation.require_instance(value.source, TeiTurnSource, "source")
    voices._require_voice_reference(value.voice, "voice")
    _validation.require_instance(value.output, OutputPreferences, "output")
    _validation.require_instance(
        value.execution_mode,
        SpeechExecutionMode,
        "execution_mode",
    )
    _validation.require_instance(
        value.text_normalization,
        TextNormalizationPolicy,
        "text_normalization",
    )
    _validation.require_instance(value.verbatim, VerbatimRequirement, "verbatim")
    _validation.require_idempotency_key(value.idempotency_key, "idempotency_key")
    _validation.require_attempt(value.attempt, "attempt")
    if value.language is not None:
        _validation.require_instance(value.language, LanguageHint, "language")


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class SpeechRequest:
    """One request to render a TEI speaker turn as speech.

    Attributes
    ----------
    source : TeiTurnSource
        TEI identity of the turn being spoken.
    text : str
        Script text of the turn; excluded from ``repr`` because it is private.
    voice : VoiceReference
        Voice to synthesise with.
    output : OutputPreferences
        Output format and timing preferences.
    execution_mode : SpeechExecutionMode
        Execution mode the caller requires or permits.
    text_normalization : TextNormalizationPolicy
        Whether the provider may normalize the text.
    verbatim : VerbatimRequirement
        How closely the audio must follow the text.
    idempotency_key : IdempotencyKey
        Key naming the logical call; constant across attempts.
    attempt : int
        Attempt number from 0 to 9,999.
    language : LanguageHint | None
        Optional language hint; ``None`` lets the provider detect.
    """

    source: TeiTurnSource
    text: str = dc.field(repr=False)
    voice: VoiceReference
    output: OutputPreferences
    execution_mode: SpeechExecutionMode
    text_normalization: TextNormalizationPolicy
    verbatim: VerbatimRequirement
    idempotency_key: IdempotencyKey
    attempt: int
    language: LanguageHint | None = None

    def __post_init__(self) -> None:
        """Validate every request field at construction time."""
        _validate_common_fields(self)
        _validation.require_script_text(
            self.text,
            "text",
            min_length=1,
            max_length=100_000,
        )
        if not any(not char.isspace() for char in self.text):
            msg = "text must contain a non-space code point."
            raise ValueError(msg)

"""Text-free submission evidence for a speech request.

A submission holds every request field except the script text, which is
replaced by its hash and length. The digests, the artefact key, and the
conformance policy are functions of the submission alone, so a worker that
resumes a queued render can judge it without the original text.
"""

import dataclasses as dc

from episodic.canonical.hashing import sha256_text
from episodic.cost.primitives import IdempotencyKey  # ruff: ignore[typing-only-first-party-import]
from episodic.speech.contracts import _validation
from episodic.speech.contracts.language import LanguageHint  # ruff: ignore[typing-only-first-party-import]
from episodic.speech.contracts.requests import (
    OutputPreferences,
    SpeechExecutionMode,
    SpeechRequest,
    TextNormalizationPolicy,
    VerbatimRequirement,
    _validate_common_fields,
)
from episodic.speech.contracts.source import TeiTurnSource  # ruff: ignore[typing-only-first-party-import]
from episodic.speech.contracts.voices import VoiceReference  # ruff: ignore[typing-only-first-party-import]


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class SpeechSubmission:
    """Immutable, text-free evidence of one speech request.

    Attributes
    ----------
    source : TeiTurnSource
        TEI identity of the turn being spoken.
    text_hash : str
        Prefixed SHA-256 digest of the request text.
    text_characters : int
        Length of the request text in Unicode code points.
    voice : VoiceReference
        Voice to synthesise with.
    output : OutputPreferences
        Output format and timing preferences.
    execution_mode : SpeechExecutionMode
        Requested execution mode.
    text_normalization : TextNormalizationPolicy
        Requested text normalization policy.
    verbatim : VerbatimRequirement
        Requested verbatim requirement.
    idempotency_key : IdempotencyKey
        Key naming the logical call; constant across attempts.
    attempt : int
        Attempt number from 0 to 9,999.
    language : LanguageHint | None
        Optional language hint.
    """

    source: TeiTurnSource
    text_hash: str
    text_characters: int
    voice: VoiceReference
    output: OutputPreferences
    execution_mode: SpeechExecutionMode
    text_normalization: TextNormalizationPolicy
    verbatim: VerbatimRequirement
    idempotency_key: IdempotencyKey
    attempt: int
    language: LanguageHint | None = None

    def __post_init__(self) -> None:
        """Validate every submission field at construction time."""
        _validate_common_fields(self)
        _validation.require_digest(self.text_hash, "text_hash")
        _validation.require_bounded_int(
            self.text_characters,
            "text_characters",
            minimum=1,
            maximum=100_000,
        )


def speech_submission(request: SpeechRequest) -> SpeechSubmission:
    """Return the text-free submission evidence for *request*.

    Parameters
    ----------
    request : SpeechRequest
        Validated request to summarise.

    Returns
    -------
    SpeechSubmission
        Submission carrying the text hash and character count in place of the
        script text.
    """
    return SpeechSubmission(
        source=request.source,
        text_hash=sha256_text(request.text),
        text_characters=len(request.text),
        voice=request.voice,
        output=request.output,
        execution_mode=request.execution_mode,
        text_normalization=request.text_normalization,
        verbatim=request.verbatim,
        idempotency_key=request.idempotency_key,
        attempt=request.attempt,
        language=request.language,
    )

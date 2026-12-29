"""Result values returned by speech adapters.

A result names stored audio without holding bytes or URLs, attests what the
adapter did, and carries transcript, timings, warnings, usage, and provenance.
A pending handle carries the submission a resuming worker needs.
"""

import dataclasses as dc
import enum
import typing as typ

from episodic.speech.contracts import _reduction, _validation
from episodic.speech.contracts.audio import AudioFormat
from episodic.speech.contracts.requests import (
    SpeechExecutionMode,
    TextNormalizationPolicy,
)
from episodic.speech.contracts.submission import SpeechSubmission
from episodic.speech.contracts.timings import (
    TimingBasis,
    Transcript,
    WordTimings,
)
from episodic.speech.contracts.usage import SpeechProvenance, SpeechRoute, SpeechUsage

if typ.TYPE_CHECKING:
    import datetime as dt

    from episodic.cost.primitives import IdempotencyKey


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class StoredAudio:
    """Bytes that exist in the object store.

    Attributes
    ----------
    object_key : str
        Speech object key under which the bytes are stored.
    content_hash : str
        Prefixed SHA-256 digest of the stored bytes.
    size_bytes : int
        Positive stored size in bytes.
    """

    object_key: str
    content_hash: str
    size_bytes: int

    def __post_init__(self) -> None:
        """Validate the key, digest, and positive size."""
        _validation.require_content_address(self.object_key, self.content_hash)
        _validation.require_positive_int(self.size_bytes, "size_bytes")


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class AudioArtefact:
    """A stored audio file and its format and duration.

    Attributes
    ----------
    stored : StoredAudio
        Stored-audio reference.
    audio_format : AudioFormat
        Format of the stored audio.
    duration_ms : int
        Positive duration in milliseconds.
    """

    stored: StoredAudio
    audio_format: AudioFormat
    duration_ms: int

    def __post_init__(self) -> None:
        """Validate the stored reference, format, and duration."""
        _validation.require_instance(self.stored, StoredAudio, "stored")
        _validation.require_instance(self.audio_format, AudioFormat, "audio_format")
        _validation.require_positive_int(self.duration_ms, "duration_ms")


class SpeechWarningCode(enum.StrEnum):
    """Facts an adapter reports that no structured field states."""

    ACCENT_NOT_APPLIED = "accent_not_applied"
    TIMINGS_ADJUSTED = "timings_adjusted"
    PROVIDER_ROUTE_SUBSTITUTED = "provider_route_substituted"
    PROVIDER_TEXT_REPAIRED = "provider_text_repaired"


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class SpeechWarning:
    """A warning code with a short human-readable label.

    Attributes
    ----------
    code : SpeechWarningCode
        Warning classification.
    detail : str
        Label of at most 500 code points.
    """

    code: SpeechWarningCode
    detail: str

    def __post_init__(self) -> None:
        """Validate the warning code and detail label."""
        _validation.require_instance(self.code, SpeechWarningCode, "code")
        _validation.require_label(self.detail, "detail", max_length=500)


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class SpeechFulfilment:
    """The adapter's mandatory attestation of what it did.

    Attributes
    ----------
    execution_mode : SpeechExecutionMode
        Execution mode actually used.
    text_normalization : TextNormalizationPolicy
        Normalization actually applied; ``automatic`` means the provider chose.
    is_language_hint_applied : bool
        Whether the requested language hint was applied.
    is_verbatim_path : bool
        Whether the render path is guaranteed verbatim.
    """

    execution_mode: SpeechExecutionMode
    text_normalization: TextNormalizationPolicy
    is_language_hint_applied: bool
    is_verbatim_path: bool

    def __post_init__(self) -> None:
        """Validate both enums and both boolean attestations."""
        _validation.require_instance(
            self.execution_mode,
            SpeechExecutionMode,
            "execution_mode",
        )
        _validation.require_instance(
            self.text_normalization,
            TextNormalizationPolicy,
            "text_normalization",
        )
        _validation.require_bool(
            self.is_language_hint_applied,
            "is_language_hint_applied",
        )
        _validation.require_bool(self.is_verbatim_path, "is_verbatim_path")


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class SpeechResult:
    """A completed speech render with its evidence.

    Attributes
    ----------
    idempotency_key : IdempotencyKey
        Echo of the request's logical-call key.
    request_fingerprint : str
        Echo of the request fingerprint.
    artefact : AudioArtefact
        Stored audio, format, and duration.
    fulfilment : SpeechFulfilment
        Adapter attestation of what it did.
    transcript : Transcript | None
        Provider transcript, when obtained.
    timings : WordTimings | None
        Word timings, when obtained.
    warnings : tuple[SpeechWarning, ...]
        Warnings for facts no structured field states.
    usage : SpeechUsage
        Billable and observed usage.
    provenance : SpeechProvenance
        Route, attempt, identifiers, and timestamps.
    """

    idempotency_key: IdempotencyKey
    request_fingerprint: str
    artefact: AudioArtefact
    fulfilment: SpeechFulfilment
    transcript: Transcript | None
    timings: WordTimings | None
    warnings: tuple[SpeechWarning, ...]
    usage: SpeechUsage
    provenance: SpeechProvenance

    def __post_init__(self) -> None:
        """Validate every result field and its one internal contradiction."""
        _validation.require_idempotency_key(self.idempotency_key)
        _validation.require_digest(self.request_fingerprint, "request_fingerprint")
        _validation.require_instance(self.artefact, AudioArtefact, "artefact")
        _validation.require_instance(self.fulfilment, SpeechFulfilment, "fulfilment")
        _validation.require_optional_instance(
            self.transcript,
            Transcript,
            "transcript",
        )
        _validation.require_optional_instance(
            self.timings,
            WordTimings,
            "timings",
        )
        _require_warnings(self.warnings)
        _validation.require_instance(self.usage, SpeechUsage, "usage")
        _validation.require_instance(self.provenance, SpeechProvenance, "provenance")
        if self._has_contradictory_normalization():
            msg = (
                "timings.basis must not be normalized_text when "
                "fulfilment.text_normalization is disabled."
            )
            raise ValueError(msg)

    def _has_contradictory_normalization(self) -> bool:
        """Return whether disabled normalization claims normalized timings."""
        return (
            self.fulfilment.text_normalization is TextNormalizationPolicy.DISABLED
            and self.timings is not None
            and self.timings.basis is TimingBasis.NORMALIZED_TEXT
        )


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class SpeechPending:
    """A provider-held render that a worker can resume.

    Attributes
    ----------
    submission : SpeechSubmission
        Immutable, text-free evidence of the original request.
    route : SpeechRoute
        Route that owns the queued render.
    provider_job_id : str
        Provider job token without ``://``.
    submitted_at : dt.datetime
        Timezone-aware submission instant with an exact fixed-offset
        :class:`datetime.timezone`. ``zoneinfo.ZoneInfo`` and other timezone
        types are rejected because their reconstruction can depend on process
        caches or carry non-importable state.
    expires_at : dt.datetime | None
        Timezone-aware expiry after ``submitted_at`` with the same
        fixed-offset timezone rule, when known. ``zoneinfo.ZoneInfo`` and
        other timezone types are rejected.
    """

    submission: SpeechSubmission
    route: SpeechRoute
    provider_job_id: str
    submitted_at: dt.datetime
    expires_at: dt.datetime | None = None

    def __post_init__(self) -> None:
        """Validate the handle's submission, route, job token, and timestamps."""
        _validation.require_instance(self.submission, SpeechSubmission, "submission")
        _validation.require_instance(self.route, SpeechRoute, "route")
        _validation.require_token(self.provider_job_id, "provider_job_id")
        if "://" in self.provider_job_id:
            msg = "provider_job_id must not contain '://'."
            raise ValueError(msg)
        _validation.require_timezone_aware(self.submitted_at, "submitted_at")
        if self.expires_at is not None:
            _validation.require_timezone_aware(self.expires_at, "expires_at")
            # Compare UTC instants so DST folds and differing zones do not
            # make equal wall-clock readings look ordered.
            submitted = _validation.utc_instant_microseconds(self.submitted_at)
            expires = _validation.utc_instant_microseconds(self.expires_at)
            if expires <= submitted:
                msg = "expires_at must be later than submitted_at."
                raise ValueError(msg)

    def __getstate__(self) -> tuple[object, ...]:
        """Return pickle state with timestamp folds encoded explicitly."""
        return (
            self.submission,
            self.route,
            self.provider_job_id,
            _reduction.encode_timestamp(self.submitted_at),
            _reduction.encode_optional_timestamp(self.expires_at),
        )

    def __setstate__(self, state: object) -> None:
        """Restore timestamp folds from :meth:`__getstate__` state."""
        (
            submission,
            route,
            job_id,
            submitted,
            expires,
        ) = typ.cast("tuple[object, object, object, object, object]", state)
        object.__setattr__(self, "submission", submission)
        object.__setattr__(self, "route", route)
        object.__setattr__(self, "provider_job_id", job_id)
        object.__setattr__(
            self,
            "submitted_at",
            _reduction.decode_timestamp(submitted),
        )
        object.__setattr__(
            self,
            "expires_at",
            _reduction.decode_optional_timestamp(expires),
        )


def _require_warnings(value: object) -> None:
    """Require a tuple of speech warnings."""
    if type(value) is not tuple:
        msg = "warnings must be a tuple."
        raise TypeError(msg)
    for warning in value:
        _validation.require_instance(warning, SpeechWarning, "warnings")


type SpeechOutcome = SpeechResult | SpeechPending

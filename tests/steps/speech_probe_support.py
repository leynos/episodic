"""Provider response execution and failure mapping for the HTTP speech probe.

The helpers decode a provider response into stored-audio evidence, build the
result or failure values, and classify transport, status, malformed-body, and
clock failures. :mod:`speech_probe_adapter`,
:mod:`test_speech_port_contract`, and :mod:`test_speech_probe_adapter` import
it.
"""

import asyncio
import base64
import dataclasses as dc
import typing as typ

from episodic.cost.ports import UsageSource
from episodic.speech.contracts import (
    AudioArtefact,
    SpeechBillingState,
    SpeechFailure,
    SpeechFailureCategory,
    SpeechFailureReason,
    SpeechFulfilment,
    SpeechPermanentError,
    SpeechProvenance,
    SpeechResult,
    SpeechRoute,
    SpeechSubmission,
    SpeechSynthesisError,
    SpeechTransientError,
    SpeechUsage,
    StoredAudio,
    speech_artefact_object_key,
    speech_request_fingerprint,
    usable_provider_token,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt

    from episodic.canonical.object_store import ObjectStorePort

_MAX_AUDIO_BYTES = 1_048_576
_POST_RENDER = "speech exchange failed after the provider accepted the call"
_MALFORMED_BODY = "speech provider returned a malformed body"
_UNAVAILABLE = "speech provider request is unavailable"
_REJECTED = "speech provider rejected the request"
_RATE_LIMITED = "speech provider rate limited the request"
_TIMEOUT = "speech provider request timed out"
_NO_RESUME = "probe adapter does not support resuming queued renders"


@dc.dataclass(frozen=True, slots=True)
class ProviderEvidence:
    """Evidence captured from one provider HTTP response."""

    request_id: str | None = None
    usage: SpeechUsage | None = None
    duration_ms: int | None = None
    stored_audio: StoredAudio | None = None
    declared_billing: SpeechBillingState | None = None

    @property
    def billing_state(self) -> SpeechBillingState:
        """Billing state this evidence establishes."""
        if self.declared_billing is not None:
            return self.declared_billing
        if self.usage is not None:
            return SpeechBillingState.BILLED
        return SpeechBillingState.UNKNOWN


@dc.dataclass(frozen=True, slots=True)
class ProbeTimestamps:
    """Submission and completion times captured around one probe exchange."""

    submitted_at: dt.datetime
    completed_at: dt.datetime


@dc.dataclass(frozen=True, slots=True)
class ProbeCall:
    """Request echo and route for one probe provider exchange."""

    submission: SpeechSubmission
    route: SpeechRoute

    def failure(
        self,
        evidence: ProviderEvidence,
        category: SpeechFailureCategory,
        reason: SpeechFailureReason,
    ) -> SpeechFailure:
        """Build failure evidence echoing this call and *evidence*."""
        submission = self.submission
        return SpeechFailure(
            category=category,
            reason=reason,
            billing_state=evidence.billing_state,
            idempotency_key=submission.idempotency_key,
            request_fingerprint=speech_request_fingerprint(submission),
            attempt=submission.attempt,
            route=self.route,
            provider_request_id=evidence.request_id,
            usage=evidence.usage,
            stored_audio=evidence.stored_audio,
        )


def not_billed_evidence() -> ProviderEvidence:
    """Return evidence for a provider call that never reached billing."""
    return ProviderEvidence(declared_billing=SpeechBillingState.NOT_BILLED)


def _count(value: object) -> int | None:
    """Return *value* as a non-negative integer, or ``None``."""
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    return value if value >= 0 else None


def provider_evidence(data: dict[str, object]) -> ProviderEvidence:
    """Build evidence from a decoded provider response mapping."""
    token = usable_provider_token(data.get("request_id"))
    characters = _count(data.get("billed_characters"))
    duration = _count(data.get("duration_ms"))
    usage: SpeechUsage | None = None
    if characters is not None:
        observed: tuple[tuple[str, int], ...] = ()
        if duration is not None:
            observed = (("output_audio_milliseconds", duration),)
        usage = SpeechUsage(
            billable=(("input_characters", characters),),
            observed=observed,
            source=UsageSource.PROVIDER,
            is_complete=True,
        )
    return ProviderEvidence(
        request_id=token,
        usage=usage,
        duration_ms=duration,
    )


def malformed_body_error(call: ProbeCall) -> SpeechPermanentError:
    """Return the error for a provider body that is not a JSON object."""
    failure = call.failure(
        ProviderEvidence(declared_billing=SpeechBillingState.UNKNOWN),
        SpeechFailureCategory.PROVIDER,
        SpeechFailureReason.MALFORMED_RESPONSE,
    )
    return SpeechPermanentError(_MALFORMED_BODY, failure=failure)


def completion_clock_error(
    call: ProbeCall, evidence: ProviderEvidence
) -> SpeechPermanentError:
    """Return the post-render failure for a completion clock error."""
    failure = call.failure(
        evidence,
        SpeechFailureCategory.POST_RENDER,
        SpeechFailureReason.MALFORMED_RESPONSE,
    )
    return SpeechPermanentError(_POST_RENDER, failure=failure)


def unsupported_resume_error(call: ProbeCall) -> SpeechPermanentError:
    """Return the error for a resumed render the probe cannot fetch."""
    failure = call.failure(
        not_billed_evidence(),
        SpeechFailureCategory.CAPABILITY,
        SpeechFailureReason.UNSUPPORTED,
    )
    return SpeechPermanentError(_NO_RESUME, failure=failure)


def transport_error(call: ProbeCall, *, is_timeout: bool) -> SpeechTransientError:
    """Map a transport failure to an unknown-billing contract error."""
    evidence = ProviderEvidence(declared_billing=SpeechBillingState.UNKNOWN)
    reason = (
        SpeechFailureReason.TIMEOUT if is_timeout else SpeechFailureReason.UNAVAILABLE
    )
    message = _TIMEOUT if is_timeout else _UNAVAILABLE
    failure = call.failure(evidence, SpeechFailureCategory.TRANSPORT, reason)
    return SpeechTransientError(message, failure=failure)


def status_error(call: ProbeCall, status_code: int) -> SpeechSynthesisError:
    """Map a non-200 provider status to a contract synthesis error."""
    if status_code == 429:
        failure = call.failure(
            not_billed_evidence(),
            SpeechFailureCategory.PROVIDER,
            SpeechFailureReason.RATE_LIMITED,
        )
        return SpeechTransientError(_RATE_LIMITED, failure=failure)
    if status_code >= 500:
        failure = call.failure(
            ProviderEvidence(declared_billing=SpeechBillingState.UNKNOWN),
            SpeechFailureCategory.PROVIDER,
            SpeechFailureReason.UNAVAILABLE,
        )
        return SpeechTransientError(_UNAVAILABLE, failure=failure)
    failure = call.failure(
        not_billed_evidence(),
        SpeechFailureCategory.PROVIDER,
        SpeechFailureReason.CONTENT_REJECTED,
    )
    return SpeechPermanentError(_REJECTED, failure=failure)


async def _audio_chunks(data: bytes) -> cabc.AsyncIterator[bytes]:
    """Yield *data* as a single object-store chunk."""
    await asyncio.sleep(0)
    yield data


async def store_probe_audio(
    store: ObjectStorePort,
    submission: SpeechSubmission,
    audio_bytes: bytes,
) -> StoredAudio:
    """Store provider audio under the contract artefact key."""
    stored = await store.put(
        speech_artefact_object_key(submission),
        _audio_chunks(audio_bytes),
        max_bytes=_MAX_AUDIO_BYTES,
    )
    return StoredAudio(
        object_key=stored.key,
        content_hash=f"sha256:{stored.sha256}",
        size_bytes=stored.size,
    )


def _post_render_error(
    call: ProbeCall,
    evidence: ProviderEvidence,
    reason: SpeechFailureReason,
    *,
    is_permanent: bool,
) -> SpeechPermanentError | SpeechTransientError:
    """Return a post-render error carrying *evidence*."""
    failure = call.failure(evidence, SpeechFailureCategory.POST_RENDER, reason)
    if is_permanent:
        return SpeechPermanentError(_POST_RENDER, failure=failure)
    return SpeechTransientError(_POST_RENDER, failure=failure)


def _probe_result(
    call: ProbeCall,
    evidence: ProviderEvidence,
    *,
    timestamps: ProbeTimestamps,
) -> SpeechResult:
    """Build a result from provider evidence already captured and stored."""
    duration = evidence.duration_ms
    stored = evidence.stored_audio
    usage = evidence.usage
    if duration is None:
        msg = "provider response is missing a usable duration"
        raise ValueError(msg)
    if stored is None or usage is None:
        msg = "provider response is missing usable evidence"
        raise ValueError(msg)
    submission = call.submission
    return SpeechResult(
        idempotency_key=submission.idempotency_key,
        request_fingerprint=speech_request_fingerprint(submission),
        artefact=AudioArtefact(
            stored=stored,
            audio_format=submission.output.audio_format,
            duration_ms=duration,
        ),
        fulfilment=SpeechFulfilment(
            execution_mode=submission.execution_mode,
            text_normalization=submission.text_normalization,
            is_language_hint_applied=True,
            is_verbatim_path=False,
        ),
        transcript=None,
        timings=None,
        warnings=(),
        usage=usage,
        provenance=SpeechProvenance(
            route=call.route,
            model_revision=None,
            attempt=submission.attempt,
            provider_request_id=evidence.request_id,
            submitted_at=timestamps.submitted_at,
            completed_at=timestamps.completed_at,
        ),
    )


async def execute_probe_success(
    store: ObjectStorePort,
    call: ProbeCall,
    data: dict[str, object],
    *,
    timestamps: ProbeTimestamps,
) -> SpeechResult:
    """Capture provider evidence, store bytes, then build a result."""
    evidence = provider_evidence(data)
    audio_bytes = _probe_audio_bytes(call, evidence, data)
    stored = await _store_probe_audio_or_raise(store, call, evidence, audio_bytes)
    return _probe_result_or_raise(
        call,
        dc.replace(evidence, stored_audio=stored),
        timestamps=timestamps,
    )


def _probe_audio_bytes(
    call: ProbeCall,
    evidence: ProviderEvidence,
    data: dict[str, object],
) -> bytes:
    """Decode base64 audio or raise a malformed post-render failure."""
    raw_audio = data.get("audio_base64")
    if not isinstance(raw_audio, str):
        raise _post_render_error(
            call,
            evidence,
            SpeechFailureReason.MALFORMED_RESPONSE,
            is_permanent=True,
        )
    try:
        return base64.b64decode(raw_audio, validate=True)
    except Exception as exc:  # D22: wrap every post-provider failure.
        raise _post_render_error(
            call,
            evidence,
            SpeechFailureReason.MALFORMED_RESPONSE,
            is_permanent=True,
        ) from exc


async def _store_probe_audio_or_raise(
    store: ObjectStorePort,
    call: ProbeCall,
    evidence: ProviderEvidence,
    audio_bytes: bytes,
) -> StoredAudio:
    """Store audio or raise an unavailable post-render failure."""
    try:
        return await store_probe_audio(store, call.submission, audio_bytes)
    except Exception as exc:  # D22: wrap every post-provider failure.
        raise _post_render_error(
            call,
            evidence,
            SpeechFailureReason.UNAVAILABLE,
            is_permanent=False,
        ) from exc


def _probe_result_or_raise(
    call: ProbeCall,
    evidence: ProviderEvidence,
    *,
    timestamps: ProbeTimestamps,
) -> SpeechResult:
    """Build a result or raise a malformed post-render failure."""
    try:
        return _probe_result(call, evidence, timestamps=timestamps)
    except Exception as exc:  # D22: wrap every post-provider failure.
        raise _post_render_error(
            call,
            evidence,
            SpeechFailureReason.MALFORMED_RESPONSE,
            is_permanent=True,
        ) from exc

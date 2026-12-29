"""Behaviour switches and value builders for the in-memory speech adapter.

The module provides the configuration flags and result, pending, and failure
builders that :class:`speech_in_memory_adapter.InMemorySpeechAdapter` uses to
produce each contract outcome. :mod:`speech_in_memory_adapter` and
:mod:`test_speech_port_contract` import it.
"""

import dataclasses as dc
import datetime as dt
import typing as typ

from episodic.cost.ports import UsageSource
from episodic.speech.contracts import (
    AudioArtefact,
    AudioCodec,
    AudioContainer,
    AudioFormat,
    SpeechBillingState,
    SpeechFailure,
    SpeechFailureCategory,
    SpeechFailureReason,
    SpeechFulfilment,
    SpeechPending,
    SpeechProvenance,
    SpeechResult,
    SpeechRoute,
    SpeechSubmission,
    SpeechUsage,
    StoredAudio,
    TextNormalizationPolicy,
    TimingBasis,
    TimingRequirement,
    Transcript,
    TranscriptVerification,
    VerbatimRequirement,
    WordTiming,
    WordTimings,
    speech_request_fingerprint,
)

if typ.TYPE_CHECKING:
    from tests.speech_in_memory_adapter import SpeechAdapterBehaviour

_SUBMITTED_AT = dt.datetime(2026, 6, 24, 8, 30, tzinfo=dt.UTC)
_COMPLETED_AT = _SUBMITTED_AT + dt.timedelta(seconds=1)
_DURATION_MS = 1_000


@dc.dataclass(frozen=True, slots=True)
class RenderInputs:
    """The submission, optional script text, and route of one fake render."""

    submission: SpeechSubmission
    text: str | None
    route: SpeechRoute


@dc.dataclass(frozen=True, slots=True)
class ProviderEvidence:
    """Provider-reported evidence captured before the object write."""

    request_id: str | None
    usage: SpeechUsage | None
    duration_ms: int


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class FailureDetails:
    """The failure classification and evidence around one post-render fault."""

    category: SpeechFailureCategory
    reason: SpeechFailureReason
    billing_state: SpeechBillingState
    stored_audio: StoredAudio | None = None
    pending: SpeechPending | None = None


def provider_evidence(
    submission: SpeechSubmission,
    behaviour: SpeechAdapterBehaviour,
) -> ProviderEvidence:
    """Return the provider evidence the fake would capture for *submission*."""
    duration_ms = 0 if behaviour.reports_zero_duration else _DURATION_MS
    if behaviour.unusable_provider_evidence:
        return ProviderEvidence(request_id=None, usage=None, duration_ms=duration_ms)
    return ProviderEvidence(
        request_id=f"req-{submission.attempt + 1}",
        usage=SpeechUsage(
            billable=(("input_characters", submission.text_characters),),
            observed=(("output_audio_milliseconds", duration_ms),),
            source=UsageSource.PROVIDER,
            is_complete=True,
        ),
        duration_ms=duration_ms,
    )


def billing_state(evidence: ProviderEvidence) -> SpeechBillingState:
    """Return the billing state implied by usable provider usage."""
    if evidence.usage is None:
        return SpeechBillingState.UNKNOWN
    return SpeechBillingState.BILLED


def audio_format(
    submission: SpeechSubmission,
    behaviour: SpeechAdapterBehaviour,
) -> AudioFormat:
    """Return the output format the fake returns for *submission*."""
    if not behaviour.outputs_mp3:
        return submission.output.audio_format
    requested = submission.output.audio_format
    return AudioFormat(
        container=AudioContainer.MP3,
        codec=AudioCodec.MP3,
        sample_rate_hz=requested.sample_rate_hz,
        channel_count=requested.channel_count,
        bit_rate_bps=128_000,
    )


def _normalization(
    submission: SpeechSubmission,
    behaviour: SpeechAdapterBehaviour,
) -> TextNormalizationPolicy:
    """Return the normalization policy the fake attests."""
    if behaviour.dishonest_attestation:
        return TextNormalizationPolicy.DISABLED
    if behaviour.always_normalizes:
        return TextNormalizationPolicy.ENABLED
    if submission.text_normalization is TextNormalizationPolicy.DISABLED:
        return TextNormalizationPolicy.DISABLED
    return TextNormalizationPolicy.ENABLED


def fulfilment(
    submission: SpeechSubmission,
    behaviour: SpeechAdapterBehaviour,
) -> SpeechFulfilment:
    """Return the fake's fulfilment attestation for *submission*."""
    return SpeechFulfilment(
        execution_mode=submission.execution_mode,
        text_normalization=_normalization(submission, behaviour),
        is_language_hint_applied=not behaviour.ignores_language,
        is_verbatim_path=True,
    )


def transcript(
    inputs: RenderInputs,
    behaviour: SpeechAdapterBehaviour,
) -> Transcript | None:
    """Return the provider transcript the fake attests."""
    text = inputs.text
    if behaviour.attests_unchecked_transcript:
        return Transcript(
            text=text or "",
            verification=TranscriptVerification.NOT_CHECKED,
        )
    if inputs.submission.verbatim is VerbatimRequirement.VERBATIM_VERIFIED:
        verification = (
            TranscriptVerification.MATCHED
            if text is not None
            else TranscriptVerification.NOT_CHECKED
        )
        return Transcript(text=text or "", verification=verification)
    return None


def timings(
    inputs: RenderInputs,
    duration_ms: int,
    behaviour: SpeechAdapterBehaviour,
) -> WordTimings | None:
    """Return word timings when the request asks for them and the fake has them."""
    if behaviour.returns_no_timings:
        return None
    if inputs.submission.output.word_timings is TimingRequirement.NONE:
        return None
    word = inputs.text[:1_000] if inputs.text else "word"
    return WordTimings(
        basis=TimingBasis.REQUEST_TEXT,
        words=(WordTiming(text=word, start_ms=0, end_ms=duration_ms),),
    )


def provenance(
    inputs: RenderInputs,
    request_id: str | None,
    behaviour: SpeechAdapterBehaviour,
) -> SpeechProvenance:
    """Return result provenance for the fake render."""
    model_revision = None if behaviour.reports_no_model_revision else "model-rev-1"
    return SpeechProvenance(
        route=inputs.route,
        model_revision=model_revision,
        attempt=inputs.submission.attempt,
        provider_request_id=request_id,
        submitted_at=_SUBMITTED_AT,
        completed_at=_COMPLETED_AT,
    )


def build_failure(
    inputs: RenderInputs,
    evidence: ProviderEvidence,
    details: FailureDetails,
) -> SpeechFailure:
    """Return a failure carrying the echoed request and captured evidence."""
    submission = inputs.submission
    return SpeechFailure(
        category=details.category,
        reason=details.reason,
        billing_state=details.billing_state,
        idempotency_key=submission.idempotency_key,
        request_fingerprint=speech_request_fingerprint(submission),
        attempt=submission.attempt,
        route=inputs.route,
        provider_request_id=evidence.request_id,
        usage=evidence.usage,
        stored_audio=details.stored_audio,
        pending=details.pending,
    )


def build_result(
    inputs: RenderInputs,
    evidence: ProviderEvidence,
    stored_audio: StoredAudio,
    behaviour: SpeechAdapterBehaviour,
) -> SpeechResult:
    """Build a result from captured provider evidence."""
    submission = inputs.submission
    artefact = AudioArtefact(
        stored=stored_audio,
        audio_format=audio_format(submission, behaviour),
        duration_ms=evidence.duration_ms,
    )
    usage = evidence.usage
    if usage is None:
        msg = "provider usage was unusable"
        raise ValueError(msg)
    return SpeechResult(
        idempotency_key=submission.idempotency_key,
        request_fingerprint=speech_request_fingerprint(submission),
        artefact=artefact,
        fulfilment=fulfilment(submission, behaviour),
        transcript=transcript(inputs, behaviour),
        timings=timings(inputs, evidence.duration_ms, behaviour),
        warnings=(),
        usage=usage,
        provenance=provenance(inputs, evidence.request_id, behaviour),
    )

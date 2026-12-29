"""In-memory speech adapter fake with configurable contract behaviours.

``InMemorySpeechAdapter`` implements :class:`episodic.speech.contracts.TTSPort`
without a network or database, so contract scenarios can exercise successful,
pending, failed, and resumed outcomes deterministically.
:mod:`test_speech_port_contract`, :mod:`speech_port_contract_scenarios`, and the
behavioural step support import it; :mod:`speech_in_memory_adapter_support`
supplies its behaviour switches and value builders.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import typing as typ

from episodic.speech.contracts import (
    SpeechBillingState,
    SpeechExecutionMode,
    SpeechFailureCategory,
    SpeechFailureReason,
    SpeechOutcome,
    SpeechPending,
    SpeechPermanentError,
    SpeechResult,
    SpeechTransientError,
    StoredAudio,
    speech_artefact_object_key,
    speech_submission,
)
from tests import speech_in_memory_adapter_support as builders
from tests import speech_support as support

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.canonical.object_store import ObjectStorePort
    from episodic.speech.contracts import SpeechRequest, SpeechSubmission

__all__ = ["InMemorySpeechAdapter", "SpeechAdapterBehaviour"]

_MAX_AUDIO_BYTES = 1_048_576
_AUDIO_BYTES = b"in-memory-speech-audio"
_SUBMITTED_AT = dt.datetime(2026, 6, 24, 8, 30, tzinfo=dt.UTC)
_DEFAULT_ROUTE = support.make_route()
_ALTERNATE_ROUTE = dc.replace(
    _DEFAULT_ROUTE,
    provider="fal",
    model="fal-model-1",
)


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class SpeechAdapterBehaviour:
    """Switches controlling the in-memory adapter's observable behaviour.

    Attributes
    ----------
    queues : bool
        Whether every synthesize call returns a pending handle.
    returns_no_timings : bool
        Whether results omit word timings.
    always_normalizes : bool
        Whether the adapter attests that it normalized text.
    ignores_language : bool
        Whether the adapter attests the language hint was not applied.
    outputs_mp3 : bool
        Whether the adapter returns MP3 audio regardless of the request.
    attests_unchecked_transcript : bool
        Whether the adapter returns an unchecked transcript.
    job_expired : bool
        Whether resuming a queued job fails as expired.
    dishonest_attestation : bool
        Whether the adapter attests disabled normalization for any request.
    reports_zero_duration : bool
        Whether the provider reports a zero-length render duration.
    unusable_provider_evidence : bool
        Whether provider identifiers and usage cannot be built.
    store_fails_once : bool
        Whether the first object-store write fails.
    resume_via_other_route : bool
        Whether a resumed render reports a different provider route.
    reports_no_model_revision : bool
        Whether provenance omits the provider model revision.
    mismatched_pending : bool
        Whether a queued handle carries a different submission and refuses resume.
    """

    queues: bool = False
    returns_no_timings: bool = False
    always_normalizes: bool = False
    ignores_language: bool = False
    outputs_mp3: bool = False
    attests_unchecked_transcript: bool = False
    job_expired: bool = False
    dishonest_attestation: bool = False
    reports_zero_duration: bool = False
    unusable_provider_evidence: bool = False
    store_fails_once: bool = False
    resume_via_other_route: bool = False
    reports_no_model_revision: bool = False
    mismatched_pending: bool = False


async def _audio_chunks() -> cabc.AsyncIterator[bytes]:
    """Yield the deterministic audio bytes the fake stores."""
    await asyncio.sleep(0)
    yield _AUDIO_BYTES


class InMemorySpeechAdapter:
    """Fake ``TTSPort`` writing real bytes through an object store."""

    def __init__(
        self,
        store: ObjectStorePort,
        *,
        behaviour: SpeechAdapterBehaviour | None = None,
    ) -> None:
        """Bind the fake to *store* and its behaviour switches."""
        self._store = store
        self._behaviour = (
            behaviour if behaviour is not None else SpeechAdapterBehaviour()
        )
        self._provider_calls = 0
        self._store_failures_remaining = int(self._behaviour.store_fails_once)
        self._job_counter = 0

    @property
    def provider_calls(self) -> int:
        """Number of provider render calls the fake has made."""
        return self._provider_calls

    async def synthesize(self, request: SpeechRequest) -> SpeechOutcome:
        """Return a queued handle or a completed result for *request*."""
        submission = speech_submission(request)
        self._provider_calls += 1
        if self._behaviour.queues or request.execution_mode in {
            SpeechExecutionMode.QUEUED,
            SpeechExecutionMode.WEBHOOK_RESUMED,
        }:
            self._job_counter += 1
            if self._behaviour.mismatched_pending:
                submission = dc.replace(submission, attempt=submission.attempt + 1)
            return SpeechPending(
                submission=submission,
                route=_DEFAULT_ROUTE,
                provider_job_id=f"job-{submission.attempt}-{self._job_counter}",
                submitted_at=_SUBMITTED_AT,
                expires_at=_SUBMITTED_AT + dt.timedelta(hours=1),
            )
        inputs = builders.RenderInputs(
            submission=submission,
            text=request.text,
            route=_DEFAULT_ROUTE,
        )
        return await self._render(inputs, resumed_from=None)

    async def resume(self, pending: SpeechPending) -> SpeechOutcome:
        """Resume the queued render named by *pending*."""
        if self._behaviour.mismatched_pending:
            msg = "mismatched handle must not be resumed"
            raise AssertionError(msg)
        if self._behaviour.job_expired:
            evidence = builders.ProviderEvidence(
                request_id=None,
                usage=None,
                duration_ms=1_000,
            )
            failure = builders.build_failure(
                builders.RenderInputs(
                    submission=pending.submission,
                    text=None,
                    route=pending.route,
                ),
                evidence,
                builders.FailureDetails(
                    category=SpeechFailureCategory.PROVIDER,
                    reason=SpeechFailureReason.JOB_EXPIRED,
                    billing_state=SpeechBillingState.NOT_BILLED,
                ),
            )
            msg = "queued speech job expired"
            raise SpeechPermanentError(msg, failure=failure)
        route = (
            _ALTERNATE_ROUTE
            if self._behaviour.resume_via_other_route
            else pending.route
        )
        inputs = builders.RenderInputs(
            submission=pending.submission,
            text=None,
            route=route,
        )
        return await self._render(inputs, resumed_from=pending)

    async def _render(
        self,
        inputs: builders.RenderInputs,
        resumed_from: SpeechPending | None,
    ) -> SpeechResult:
        """Store provider bytes and build a result or post-render failure."""
        evidence = builders.provider_evidence(inputs.submission, self._behaviour)
        try:
            stored_audio = await self._store_audio(inputs.submission)
        except Exception as exc:  # D22: wrap every post-provider failure.
            failure = builders.build_failure(
                inputs,
                evidence,
                builders.FailureDetails(
                    category=SpeechFailureCategory.POST_RENDER,
                    reason=SpeechFailureReason.UNAVAILABLE,
                    billing_state=builders.billing_state(evidence),
                    pending=resumed_from,
                ),
            )
            msg = "speech audio storage failed after the provider render"
            raise SpeechTransientError(msg, failure=failure) from exc
        try:
            return builders.build_result(
                inputs,
                evidence,
                stored_audio,
                self._behaviour,
            )
        except Exception as exc:  # D22: wrap every post-provider failure.
            failure = builders.build_failure(
                inputs,
                evidence,
                builders.FailureDetails(
                    category=SpeechFailureCategory.POST_RENDER,
                    reason=SpeechFailureReason.MALFORMED_RESPONSE,
                    billing_state=builders.billing_state(evidence),
                    stored_audio=stored_audio,
                    pending=resumed_from,
                ),
            )
            msg = "speech result could not be built after the provider render"
            raise SpeechPermanentError(msg, failure=failure) from exc

    async def _store_audio(self, submission: SpeechSubmission) -> StoredAudio:
        """Write real bytes under the artefact key and return their content address."""
        if self._store_failures_remaining > 0:
            self._store_failures_remaining -= 1
            msg = "simulated object-store failure"
            raise OSError(msg)
        key = speech_artefact_object_key(submission)
        stored = await self._store.put(
            key,
            _audio_chunks(),
            max_bytes=_MAX_AUDIO_BYTES,
        )
        return StoredAudio(
            object_key=stored.key,
            content_hash=f"sha256:{stored.sha256}",
            size_bytes=stored.size,
        )

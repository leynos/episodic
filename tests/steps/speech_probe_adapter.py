"""HTTP probe adapter that drives the speech contract against Vidai Mock.

``ProbeSpeechAdapter`` implements :class:`episodic.speech.contracts.TTSPort` by
POSTing provider-shaped payloads to the Vidai Mock speech endpoint, storing the
returned audio through an object store, and mapping HTTP failures to domain
errors. :mod:`speech_probe_payload` builds the request body,
:mod:`speech_probe_support` executes and maps responses, and
:mod:`test_speech_probe_adapter`, :mod:`test_speech_port_contract`, and
:mod:`speech_port_contract_support` import it.
"""

import dataclasses as dc
import typing as typ

import httpx

from episodic.runtime_providers import Clock, utc_now
from episodic.speech.contracts import (
    SpeechBillingState,
    SpeechOutcome,
    SpeechPermanentError,
    SpeechRoute,
    speech_submission,
)
from tests import speech_support as support
from tests.steps.speech_probe_payload import probe_outbound_payload
from tests.steps.speech_probe_support import (
    ProbeCall,
    ProbeTimestamps,
    ProviderEvidence,
    completion_clock_error,
    execute_probe_success,
    malformed_body_error,
    provider_evidence,
    status_error,
    transport_error,
    unsupported_resume_error,
)

if typ.TYPE_CHECKING:
    from episodic.canonical.object_store import ObjectStorePort
    from episodic.speech.contracts import SpeechPending, SpeechRequest


@dc.dataclass(frozen=True, slots=True)
class ProbeSpeechConfig:
    """Connection and request settings for :class:`ProbeSpeechAdapter`.

    Attributes
    ----------
    base_url : str
        Provider base URL ending in ``/v1``.
    duration_ms : int
        Value sent in the ``X-Speech-Duration-Ms`` header.
    extra_headers : tuple[tuple[str, str], ...]
        Additional headers, such as Vidai Mock control headers.
    route : SpeechRoute | None
        Route attested in results; defaults to the canonical probe route.
    clock : Clock
        Time source for result provenance timestamps.
    """

    base_url: str
    duration_ms: int = 1_000
    extra_headers: tuple[tuple[str, str], ...] = ()
    route: SpeechRoute | None = None
    clock: Clock = utc_now


class ProbeSpeechAdapter:
    """TTSPort adapter that exchanges provider-shaped JSON over HTTP."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        store: ObjectStorePort,
        config: ProbeSpeechConfig,
    ) -> None:
        """Bind the probe to *client*, *store*, and *config*."""
        self._client = client
        self._store = store
        self._url = f"{config.base_url.rstrip('/')}/speech/render"
        self._duration_ms = config.duration_ms
        self._extra_headers = config.extra_headers
        self._route = config.route if config.route is not None else support.make_route()
        self._clock = config.clock
        self._provider_calls = 0

    @property
    def provider_calls(self) -> int:
        """Number of provider render calls the probe has made."""
        return self._provider_calls

    async def synthesize(self, request: SpeechRequest) -> SpeechOutcome:
        """Exchange *request* with the provider and return an unchecked outcome."""
        submission = speech_submission(request)
        call = ProbeCall(submission=submission, route=self._route)
        submitted_at = self._clock()
        self._provider_calls += 1
        response = await self._post_or_raise(request, call)
        try:
            completed_at = self._clock()
        except Exception as exc:  # D22: wrap every post-provider failure.
            evidence = self._response_evidence(response, call)
            raise completion_clock_error(call, evidence) from exc
        data = self._decoded_response(response, call)
        timestamps = ProbeTimestamps(
            submitted_at=submitted_at,
            completed_at=completed_at,
        )
        return await execute_probe_success(
            self._store,
            call,
            data,
            timestamps=timestamps,
        )

    async def _post_or_raise(
        self, request: SpeechRequest, call: ProbeCall
    ) -> httpx.Response:
        """Send the request and map transport or status failures."""
        try:
            response = await self._post(request)
        except httpx.HTTPError as exc:
            is_timeout = isinstance(exc, httpx.TimeoutException)
            raise transport_error(call, is_timeout=is_timeout) from exc
        if response.status_code != httpx.codes.OK:
            raise status_error(call, response.status_code)
        return response

    def _response_evidence(
        self, response: httpx.Response, call: ProbeCall
    ) -> ProviderEvidence:
        """Return provider evidence for *response*, or unknown when undecodable."""
        try:
            data = self._decoded_response(response, call)
        except SpeechPermanentError:
            return ProviderEvidence(declared_billing=SpeechBillingState.UNKNOWN)
        return provider_evidence(data)

    def _decoded_response(
        self,
        response: httpx.Response,
        call: ProbeCall,
    ) -> dict[str, object]:
        """Decode a provider JSON object or raise a malformed-body error."""
        try:
            data = response.json()
        except (ValueError, RecursionError) as exc:
            raise malformed_body_error(call) from exc
        if not isinstance(data, dict):
            raise malformed_body_error(call)
        return data

    async def resume(self, pending: SpeechPending) -> SpeechOutcome:
        """Refuse queued resumption, which the probe adapter does not support."""
        call = ProbeCall(submission=pending.submission, route=self._route)
        raise unsupported_resume_error(call)

    async def _post(self, request: SpeechRequest) -> httpx.Response:
        """Send the provider-shaped request body with the probe's headers."""
        headers = {
            "Content-Type": "application/json",
            "X-Speech-Duration-Ms": str(self._duration_ms),
            **dict(self._extra_headers),
        }
        return await self._client.post(
            self._url,
            json=probe_outbound_payload(request, self._route),
            headers=headers,
        )

"""Probe adapter failure-evidence and clock tests.

The tests exercise :class:`speech_probe_adapter.ProbeSpeechAdapter` against
:mod:`speech_probe_support` and :mod:`speech_port_contract_scenarios` to prove
that transport, status, malformed-body, and clock failures preserve captured
evidence and never lose billed audio.
"""

import datetime as dt
import typing as typ

import httpx
import pytest

from episodic.canonical.storage.filesystem_object_store import FilesystemObjectStore
from episodic.runtime_providers import Clock, utc_now
from episodic.speech.contracts import (
    SpeechBillingState,
    SpeechFailure,
    SpeechFailureCategory,
    SpeechFailureReason,
    SpeechPermanentError,
    SpeechRequest,
    SpeechResult,
    SpeechTransientError,
    speech_request_fingerprint,
    speech_submission,
)
from tests import speech_port_contract_scenarios as scenarios
from tests import speech_support as support
from tests.steps.speech_probe_adapter import ProbeSpeechAdapter, ProbeSpeechConfig

_CHECK = "speech contract assertion failed"
if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib

_DEEP_JSON_DEPTH = 100_000
_CLOCK_START = dt.datetime(2026, 12, 19, 12, 0, tzinfo=dt.UTC)
_CLOCK_END = _CLOCK_START + dt.timedelta(seconds=1)
_AUDIO_BASE64 = "dmlkYWktbW9jay1zcGVlY2gtYXVkaW8="
_EVIDENCE_MESSAGE = "Probe failures preserve call evidence with unknown billing."


def _probe_with_transport(
    store: FilesystemObjectStore,
    handler: cabc.Callable[[httpx.Request], httpx.Response],
    *,
    clock: Clock | None = None,
) -> tuple[ProbeSpeechAdapter, httpx.AsyncClient]:
    """Return a probe adapter and client backed by *handler*."""
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = ProbeSpeechConfig(
        base_url="http://probe.test/v1", clock=clock if clock is not None else utc_now
    )
    return ProbeSpeechAdapter(client, store, config), client


def _raise_read_timeout(request: httpx.Request) -> httpx.Response:
    """Raise a read timeout for an ambiguous provider exchange."""
    msg = "simulated read timeout"
    raise httpx.ReadTimeout(msg, request=request)


def _unavailable_response(_request: httpx.Request) -> httpx.Response:
    """Return an ambiguous provider 503 response."""
    return httpx.Response(503, json={"error": {"status": 503}})


def _deep_nested_response(_request: httpx.Request) -> httpx.Response:
    """Return a deeply nested JSON body that exhausts decoder recursion."""
    body = b"[" * _DEEP_JSON_DEPTH + b"]" * _DEEP_JSON_DEPTH
    return httpx.Response(200, content=body)


def _malformed_body_response(_request: httpx.Request) -> httpx.Response:
    """Return an undecodable 200 response."""
    return httpx.Response(200, content=b"not json")


def _failing_submission_clock() -> Clock:
    """Return a clock that fails before any HTTP request is dispatched."""

    def clock() -> dt.datetime:
        """Raise before the probe can dispatch a provider call."""
        msg = "simulated submission clock failure"
        raise RuntimeError(msg)

    return clock


def _failing_completion_clock() -> Clock:
    """Return a clock that yields one submission time and then fails."""
    is_first = True

    def clock() -> dt.datetime:
        """Return the submission time once, then raise."""
        nonlocal is_first
        if is_first:
            is_first = False
            return _CLOCK_START
        msg = "simulated clock failure"
        raise RuntimeError(msg)

    return clock


def _two_tick_clock() -> Clock:
    """Return a clock yielding the submission and completion timestamps."""
    ticks = iter((_CLOCK_START, _CLOCK_END))
    return lambda: next(ticks)


def _success_response(_request: httpx.Request) -> httpx.Response:
    """Return a valid provider response for the injected-clock test."""
    return httpx.Response(
        200,
        json={
            "request_id": "req-clock",
            "audio_base64": _AUDIO_BASE64,
            "billed_characters": 7,
            "duration_ms": 1_000,
        },
    )


def _assert_probe_failure_evidence(
    failure: SpeechFailure,
    request: SpeechRequest,
    adapter: ProbeSpeechAdapter,
    *,
    billing_state: SpeechBillingState = SpeechBillingState.UNKNOWN,
) -> None:
    """Assert failure evidence echoes the call with the expected billing."""
    submission = speech_submission(request)
    assert failure.billing_state is billing_state, _EVIDENCE_MESSAGE
    assert failure.idempotency_key == request.idempotency_key, _EVIDENCE_MESSAGE
    assert failure.request_fingerprint == speech_request_fingerprint(submission), (
        _EVIDENCE_MESSAGE
    )
    assert failure.attempt == request.attempt, _EVIDENCE_MESSAGE
    assert failure.route == support.make_route(), _EVIDENCE_MESSAGE
    assert adapter.provider_calls == 1, _EVIDENCE_MESSAGE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "category", "reason"),
    [
        pytest.param(
            _raise_read_timeout,
            SpeechFailureCategory.TRANSPORT,
            SpeechFailureReason.TIMEOUT,
            id="transport-timeout",
        ),
        pytest.param(
            _unavailable_response,
            SpeechFailureCategory.PROVIDER,
            SpeechFailureReason.UNAVAILABLE,
            id="server-error",
        ),
    ],
)
async def test_probe_ambiguous_failures_use_unknown_billing(
    tmp_path: pathlib.Path,
    handler: cabc.Callable[[httpx.Request], httpx.Response],
    category: SpeechFailureCategory,
    reason: SpeechFailureReason,
) -> None:
    """Probe failures preserve call evidence with unknown billing.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Temporary directory for the test.
    handler : cabc.Callable[[httpx.Request], httpx.Response]
        Mock transport handler producing the provider response.
    category : SpeechFailureCategory
        Expected failure category.
    reason : SpeechFailureReason
        Expected failure reason.
    """
    store = FilesystemObjectStore(tmp_path / "objects")
    adapter, client = _probe_with_transport(store, handler)
    request = scenarios.contract_request()
    try:
        with pytest.raises(SpeechTransientError) as excinfo:
            await adapter.synthesize(request)
    finally:
        await client.aclose()
    failure = excinfo.value.failure
    assert failure.category is category, _EVIDENCE_MESSAGE
    assert failure.reason is reason, _EVIDENCE_MESSAGE
    _assert_probe_failure_evidence(failure, request, adapter)


@pytest.mark.asyncio
async def test_probe_deep_json_failure_keeps_evidence(tmp_path: pathlib.Path) -> None:
    """A deeply nested success body becomes a failure with call evidence.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Temporary directory for the test.
    """
    store = FilesystemObjectStore(tmp_path / "objects")
    adapter, client = _probe_with_transport(store, _deep_nested_response)
    request = scenarios.contract_request()
    try:
        with pytest.raises(SpeechPermanentError) as excinfo:
            await adapter.synthesize(request)
    finally:
        await client.aclose()
    failure = excinfo.value.failure
    assert failure.category is SpeechFailureCategory.PROVIDER, _EVIDENCE_MESSAGE
    assert failure.reason is SpeechFailureReason.MALFORMED_RESPONSE, _EVIDENCE_MESSAGE
    _assert_probe_failure_evidence(failure, request, adapter)


@pytest.mark.asyncio
async def test_probe_uses_injected_clock(tmp_path: pathlib.Path) -> None:
    """Probe provenance timestamps come from the configured clock.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Temporary directory for the test.
    """
    store = FilesystemObjectStore(tmp_path / "objects")
    adapter, client = _probe_with_transport(
        store, _success_response, clock=_two_tick_clock()
    )
    request = scenarios.contract_request()
    try:
        outcome = await adapter.synthesize(request)
    finally:
        await client.aclose()
    assert isinstance(outcome, SpeechResult), _CHECK
    assert outcome.provenance.submitted_at == _CLOCK_START, _CHECK
    assert outcome.provenance.completed_at == _CLOCK_END, _CHECK


async def _clock_failure_outcome(
    tmp_path: pathlib.Path, handler: cabc.Callable[[httpx.Request], httpx.Response]
) -> tuple[SpeechFailure, SpeechRequest, ProbeSpeechAdapter]:
    """Run a failing completion clock over *handler* and return its failure."""
    store = FilesystemObjectStore(tmp_path / "objects")
    adapter, client = _probe_with_transport(
        store, handler, clock=_failing_completion_clock()
    )
    request = scenarios.contract_request()
    try:
        with pytest.raises(SpeechPermanentError) as excinfo:
            await adapter.synthesize(request)
    finally:
        await client.aclose()
    return excinfo.value.failure, request, adapter


@pytest.mark.asyncio
async def test_probe_submission_clock_failure_makes_no_provider_call(
    tmp_path: pathlib.Path,
) -> None:
    """A submission clock failure leaves the provider call count at zero.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Temporary directory for the test.
    """
    store = FilesystemObjectStore(tmp_path / "objects")
    adapter, client = _probe_with_transport(
        store, _success_response, clock=_failing_submission_clock()
    )
    request = scenarios.contract_request()
    try:
        with pytest.raises(RuntimeError, match="submission clock"):
            await adapter.synthesize(request)
    finally:
        await client.aclose()
    assert adapter.provider_calls == 0, _CHECK


def _assert_clock_failure(
    failure: SpeechFailure,
    request: SpeechRequest,
    adapter: ProbeSpeechAdapter,
    *,
    billing_state: SpeechBillingState = SpeechBillingState.UNKNOWN,
) -> None:
    """Assert a completion clock failure carries the expected evidence."""
    assert failure.category is SpeechFailureCategory.POST_RENDER, _EVIDENCE_MESSAGE
    assert failure.reason is SpeechFailureReason.MALFORMED_RESPONSE, _EVIDENCE_MESSAGE
    _assert_probe_failure_evidence(
        failure, request, adapter, billing_state=billing_state
    )


@pytest.mark.asyncio
async def test_probe_completion_clock_failure_keeps_evidence(
    tmp_path: pathlib.Path,
) -> None:
    """A completion clock failure keeps evidence from a decodable response.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Temporary directory for the test.
    """
    failure, request, adapter = await _clock_failure_outcome(
        tmp_path, _success_response
    )
    assert failure.provider_request_id == "req-clock", _EVIDENCE_MESSAGE
    assert failure.usage is not None, _EVIDENCE_MESSAGE
    _assert_clock_failure(
        failure, request, adapter, billing_state=SpeechBillingState.BILLED
    )


@pytest.mark.asyncio
async def test_probe_completion_clock_failure_without_body_uses_unknown_billing(
    tmp_path: pathlib.Path,
) -> None:
    """A completion clock failure without decodable evidence uses unknown billing.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Temporary directory for the test.
    """
    failure, request, adapter = await _clock_failure_outcome(
        tmp_path, _malformed_body_response
    )
    assert failure.provider_request_id is None, _EVIDENCE_MESSAGE
    _assert_clock_failure(failure, request, adapter)

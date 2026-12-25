"""Unit tests for retry and transport behaviour in the OpenAI adapter.

These tests drive `OpenAICompatibleLLMAdapter` through an ``httpx`` mock
transport, so no network is used. HTTP 429 and 5xx responses, and transport
errors, are retried up to ``max_attempts``. An exhausted budget surfaces as
`LLMTransientProviderError`. Other HTTP statuses, malformed JSON, and non-object
JSON surface as `LLMProviderResponseError`.
"""

import json
import typing as typ

import httpx
import pytest

from episodic.llm import LLMProviderResponseError, LLMTransientProviderError
from episodic.observability import RecordingTracer
from tests.llm_observability_support import RecordingMetrics

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from openai_test_types import (
        _OpenAIAdapterFactory,
        _OpenAIJsonResponseBuilder,
        _OpenAIRequestBuilder,
    )

_CONNECT_FAILED_MESSAGE = "connect failed"
_OFFLINE_MESSAGE = "still offline"


def _static_content_handler(
    content: bytes,
) -> cabc.Callable[[httpx.Request], httpx.Response]:
    """Return a handler that always responds with the given raw JSON-typed content."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Return a 200 response carrying the stored raw content.

        Returns
        -------
        httpx.Response
            JSON-typed response with the stored content for any request.
        """
        del request
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=content,
        )

    return handler


def _make_fail_once_handler(
    first_call: cabc.Callable[[httpx.Request], httpx.Response],
    second_call: cabc.Callable[[httpx.Request], httpx.Response],
) -> tuple[cabc.Callable[[httpx.Request], httpx.Response], list[int]]:
    """Return a handler and counter that route the first call separately."""
    counter: list[int] = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        """Route the first request to first_call and later ones to second_call.

        Returns
        -------
        httpx.Response
            Response produced by whichever delegate handles the request.
        """
        counter[0] += 1
        if counter[0] == 1:
            return first_call(request)
        return second_call(request)

    return handler, counter


@pytest.mark.asyncio
async def test_generate_retries_transient_failure_then_succeeds(
    openai_adapter_factory: _OpenAIAdapterFactory,
    openai_json_response: _OpenAIJsonResponseBuilder,
    openai_request_builder: _OpenAIRequestBuilder,
) -> None:
    """Retry retryable provider failures before succeeding."""
    tracer = RecordingTracer()
    metrics = RecordingMetrics()
    handler, counter = _make_fail_once_handler(
        first_call=lambda r: openai_json_response(
            {"error": {"message": "rate limited"}}, 429
        ),
        second_call=lambda r: openai_json_response({
            "id": "chatcmpl-456",
            "model": "gpt-4o-mini",
            "choices": [{"message": {"content": "Recovered."}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
        }),
    )

    async with openai_adapter_factory(
        transport=httpx.MockTransport(handler),
        max_attempts=2,
        retry_delay_seconds=0,
        tracer=tracer,
        metrics=metrics,
    ) as adapter:
        response = await adapter.generate(openai_request_builder())

    assert counter[0] == 2, "adapter should retry once after a transient 429 response"
    assert response.text == "Recovered.", (
        "adapter should return the successful retry payload text"
    )

    retry_span, failed_attempt, successful_attempt, _ = tracer.spans
    assert retry_span.name == "llm.provider_retries", retry_span
    assert retry_span.attributes == {
        "operation": "chat_completions",
        "outcome": "success",
    }, retry_span
    assert retry_span.is_completed, retry_span
    assert failed_attempt.attributes["failure_category"] == "provider.transient", (
        failed_attempt
    )
    assert successful_attempt.attributes["outcome"] == "success", successful_attempt
    assert [name for name, _ in metrics.counters] == ["llm.provider_request"] * 2, (
        metrics.counters
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [400, 404])
async def test_generate_rejects_non_retryable_http_status(
    status_code: int,
    openai_adapter_factory: _OpenAIAdapterFactory,
    openai_json_response: _OpenAIJsonResponseBuilder,
    openai_request_builder: _OpenAIRequestBuilder,
) -> None:
    """Non-retryable provider HTTP responses surface as response errors."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Return an error response with the parametrized non-retryable status.

        Returns
        -------
        httpx.Response
            Response carrying the HTTP status, with a JSON error body holding a
            "bad request" message.
        """
        del request
        return openai_json_response(
            {"error": {"message": "bad request"}},
            status_code,
        )

    async with openai_adapter_factory(
        transport=httpx.MockTransport(handler)
    ) as adapter:
        with pytest.raises(LLMProviderResponseError, match="non-retryable"):
            await adapter.generate(openai_request_builder())


@pytest.mark.asyncio
async def test_generate_rejects_redirect_http_status(
    openai_adapter_factory: _OpenAIAdapterFactory,
    openai_json_response: _OpenAIJsonResponseBuilder,
    openai_request_builder: _OpenAIRequestBuilder,
) -> None:
    """Redirect provider responses surface as response errors."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Return a 302 redirect response with an empty JSON body.

        Returns
        -------
        httpx.Response
            Redirect response for any request.
        """
        del request
        return openai_json_response({}, 302)

    async with openai_adapter_factory(
        transport=httpx.MockTransport(handler)
    ) as adapter:
        with pytest.raises(LLMProviderResponseError, match="redirect response"):
            await adapter.generate(openai_request_builder())


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [500, 503])
async def test_generate_retries_retryable_http_5xx_then_fails(
    status_code: int,
    openai_adapter_factory: _OpenAIAdapterFactory,
    openai_json_response: _OpenAIJsonResponseBuilder,
    openai_request_builder: _OpenAIRequestBuilder,
) -> None:
    """Retryable 5xx provider responses exhaust retries as transient failures."""
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        """Count the attempt and return the parametrized 5xx error response.

        Returns
        -------
        httpx.Response
            Response carrying the HTTP status, with a JSON error body holding a
            "server error" message.
        """
        nonlocal attempts
        del request
        attempts += 1
        return openai_json_response(
            {"error": {"message": "server error"}},
            status_code,
        )

    async with openai_adapter_factory(
        transport=httpx.MockTransport(handler),
        max_attempts=2,
        retry_delay_seconds=0,
    ) as adapter:
        with pytest.raises(LLMTransientProviderError, match="exhausting retries"):
            await adapter.generate(openai_request_builder())

    assert attempts == 2, "adapter should exhaust two attempts on retryable 5xx errors"


@pytest.mark.asyncio
async def test_generate_retries_transport_failures_then_succeeds(
    openai_adapter_factory: _OpenAIAdapterFactory,
    openai_json_response: _OpenAIJsonResponseBuilder,
    openai_request_builder: _OpenAIRequestBuilder,
) -> None:
    """Transport failures are retried using the same transient policy as 429s."""

    def _raise_connect_error(request: httpx.Request) -> httpx.Response:
        """Raise a connect error for the given request.

        Raises
        ------
        httpx.ConnectError
            Always, with the "connect failed" message.
        """
        raise httpx.ConnectError(_CONNECT_FAILED_MESSAGE, request=request)

    handler, counter = _make_fail_once_handler(
        first_call=_raise_connect_error,
        second_call=lambda r: openai_json_response({
            "id": "chatcmpl-transport",
            "model": "gpt-4o-mini",
            "choices": [{"message": {"content": "Recovered after connect error."}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 6, "total_tokens": 26},
        }),
    )

    async with openai_adapter_factory(
        transport=httpx.MockTransport(handler),
        max_attempts=2,
        retry_delay_seconds=0,
    ) as adapter:
        response = await adapter.generate(openai_request_builder())

    assert counter[0] == 2, "adapter should retry once after a transport failure"
    assert response.text == "Recovered after connect error.", (
        "adapter should return the successful response after a transport retry"
    )


@pytest.mark.asyncio
async def test_generate_raises_after_exhausting_transport_retries(
    openai_adapter_factory: _OpenAIAdapterFactory,
    openai_request_builder: _OpenAIRequestBuilder,
) -> None:
    """Exhausted transport retries surface as transient provider failures."""
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        """Count the attempt and raise a connect error for the request.

        Raises
        ------
        httpx.ConnectError
            Always, with the "still offline" message.
        """
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError(_OFFLINE_MESSAGE, request=request)

    async with openai_adapter_factory(
        transport=httpx.MockTransport(handler),
        max_attempts=2,
        retry_delay_seconds=0,
    ) as adapter:
        with pytest.raises(LLMTransientProviderError, match="exhausting retries"):
            await adapter.generate(openai_request_builder())

    assert attempts == 2, "adapter should stop after the configured retry limit"


@pytest.mark.asyncio
async def test_generate_rejects_malformed_json_response(
    openai_adapter_factory: _OpenAIAdapterFactory,
    openai_request_builder: _OpenAIRequestBuilder,
) -> None:
    """Malformed provider JSON surfaces as a non-retryable response error."""
    async with openai_adapter_factory(
        transport=httpx.MockTransport(_static_content_handler(b"not-json"))
    ) as adapter:
        with pytest.raises(LLMProviderResponseError, match="malformed JSON"):
            await adapter.generate(openai_request_builder())


@pytest.mark.asyncio
async def test_generate_rejects_malformed_json_bytes_response(
    openai_adapter_factory: _OpenAIAdapterFactory,
    openai_request_builder: _OpenAIRequestBuilder,
) -> None:
    """Invalidly encoded provider JSON bytes use the malformed JSON error path."""
    async with openai_adapter_factory(
        transport=httpx.MockTransport(_static_content_handler(b"\xff"))
    ) as adapter:
        with pytest.raises(LLMProviderResponseError, match="malformed JSON"):
            await adapter.generate(openai_request_builder())


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [["not an object"], "scalar", 123])
async def test_generate_rejects_non_object_json_response(
    payload: object,
    openai_adapter_factory: _OpenAIAdapterFactory,
    openai_request_builder: _OpenAIRequestBuilder,
) -> None:
    """Non-object provider JSON payloads surface as response errors."""
    async with openai_adapter_factory(
        transport=httpx.MockTransport(
            _static_content_handler(json.dumps(payload).encode("utf-8"))
        )
    ) as adapter:
        with pytest.raises(LLMProviderResponseError, match="non-object JSON"):
            await adapter.generate(openai_request_builder())

"""Correlation tests for the OpenAI-compatible LLM adapter."""

import typing as typ

import httpx
import pytest

from episodic.llm.openai_adapter import (
    OpenAICompatibleLLMAdapter,
    OpenAICompatibleLLMConfig,
)
from episodic.request_correlation import correlate_client, correlation_id_var

if typ.TYPE_CHECKING:
    from episodic.llm import LLMRequest
    from openai_test_types import (
        _OpenAIJsonResponseBuilder,
        _OpenAIRequestBuilder,
    )

_CORRELATION_ID = "0195f1d2-3c4b-7a8d-9e0f-112233445566"
_BASE_URL = "https://example.test/v1"
_API_KEY = "test-key"


def _success_payload() -> dict[str, object]:
    """Build a valid chat-completions response payload."""
    return {
        "id": "chatcmpl-correlation",
        "model": "gpt-4o-mini",
        "choices": [
            {
                "message": {"content": "Draft intro copy."},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 12,
            "completion_tokens": 7,
            "total_tokens": 19,
        },
    }


def _recording_transport() -> tuple[httpx.MockTransport, list[httpx.Request]]:
    """Return a mock transport and the requests it observes."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record each request and return a valid completion."""
        seen.append(request)
        return httpx.Response(200, json=_success_payload())

    return httpx.MockTransport(handler), seen


def _owned_adapter(
    transport: httpx.MockTransport,
    *,
    correlation_header_name: str = "X-Correlation-ID",
) -> OpenAICompatibleLLMAdapter:
    """Build an adapter that owns its correlated HTTP client."""
    return OpenAICompatibleLLMAdapter(
        config=OpenAICompatibleLLMConfig(
            base_url=_BASE_URL,
            api_key=_API_KEY,
            max_attempts=1,
            correlation_header_name=correlation_header_name,
            transport=transport,
        ),
    )


async def _generate_with_identifier(
    adapter: OpenAICompatibleLLMAdapter,
    request: LLMRequest,
    identifier: str | None,
) -> None:
    """Run one generation with *identifier* active, restoring the context after."""
    token = correlation_id_var.set(identifier)
    try:
        await adapter.generate(request)
    finally:
        correlation_id_var.reset(token)


@pytest.mark.asyncio
async def test_owned_client_sends_header(
    openai_request_builder: _OpenAIRequestBuilder,
) -> None:
    """An owned client sends the active identifier on the request."""
    transport, seen = _recording_transport()
    adapter = _owned_adapter(transport)
    try:
        await _generate_with_identifier(
            adapter,
            openai_request_builder(),
            _CORRELATION_ID,
        )
    finally:
        await adapter.aclose()

    assert len(seen) == 1, "the adapter must send exactly one provider request"
    assert seen[0].headers["x-correlation-id"] == _CORRELATION_ID, (
        "the owned client must propagate the active request identifier"
    )


@pytest.mark.asyncio
async def test_owned_client_omits_header_without_identifier(
    openai_request_builder: _OpenAIRequestBuilder,
) -> None:
    """No correlation header is sent when no identifier is active."""
    transport, seen = _recording_transport()
    adapter = _owned_adapter(transport)
    try:
        await _generate_with_identifier(adapter, openai_request_builder(), None)
    finally:
        await adapter.aclose()

    assert "x-correlation-id" not in seen[0].headers, (
        "outside a request the provider must not receive a correlation header"
    )


@pytest.mark.asyncio
async def test_owned_client_honours_custom_header(
    openai_request_builder: _OpenAIRequestBuilder,
) -> None:
    """The configured header name is used outbound by the owned client."""
    transport, seen = _recording_transport()
    adapter = _owned_adapter(transport, correlation_header_name="X-Request-ID")
    try:
        await _generate_with_identifier(
            adapter,
            openai_request_builder(),
            _CORRELATION_ID,
        )
    finally:
        await adapter.aclose()

    assert seen[0].headers["x-request-id"] == _CORRELATION_ID, (
        "the owned client must use the configured correlation header name"
    )
    assert "x-correlation-id" not in seen[0].headers, (
        "the default header must not also be sent"
    )


@pytest.mark.asyncio
async def test_retrofitted_injected_client_sends_header(
    openai_request_builder: _OpenAIRequestBuilder,
) -> None:
    """An injected client wrapped with ``correlate_client`` sends the header."""
    transport, seen = _recording_transport()
    client = correlate_client(httpx.AsyncClient(transport=transport))
    adapter = OpenAICompatibleLLMAdapter(
        config=OpenAICompatibleLLMConfig(
            base_url=_BASE_URL,
            api_key=_API_KEY,
            max_attempts=1,
        ),
        client=client,
    )
    try:
        await _generate_with_identifier(
            adapter,
            openai_request_builder(),
            _CORRELATION_ID,
        )
    finally:
        await adapter.aclose()
        await client.aclose()

    assert seen[0].headers["x-correlation-id"] == _CORRELATION_ID, (
        "a retrofitted injected client must carry the active identifier"
    )


@pytest.mark.asyncio
async def test_retrofitted_injected_client_preserves_caller_header(
    openai_request_builder: _OpenAIRequestBuilder,
) -> None:
    """A caller-set correlation header on an injected client is not overwritten."""
    transport, seen = _recording_transport()
    client = httpx.AsyncClient(
        transport=transport,
        headers={"X-Correlation-ID": "CALLER-SET"},
    )
    correlate_client(client)
    adapter = OpenAICompatibleLLMAdapter(
        config=OpenAICompatibleLLMConfig(
            base_url=_BASE_URL,
            api_key=_API_KEY,
            max_attempts=1,
        ),
        client=client,
    )
    try:
        await _generate_with_identifier(
            adapter,
            openai_request_builder(),
            _CORRELATION_ID,
        )
    finally:
        await adapter.aclose()
        await client.aclose()

    assert seen[0].headers["x-correlation-id"] == "CALLER-SET", (
        "a caller-set header must not be overwritten by correlation"
    )


@pytest.mark.parametrize(
    "header_name",
    [
        pytest.param("", id="empty"),
        pytest.param("   ", id="whitespace"),
        pytest.param("traceparent", id="traceparent"),
        pytest.param("TraceState", id="tracestate"),
        pytest.param(123, id="non-string"),
    ],
)
def test_config_rejects_invalid_correlation_header_name(header_name: object) -> None:
    """Invalid header names fail at config construction, not at request time."""
    with pytest.raises(ValueError, match="correlation_header_name"):
        _ = OpenAICompatibleLLMConfig(
            base_url=_BASE_URL,
            api_key=_API_KEY,
            correlation_header_name=typ.cast("str", header_name),
        )


def test_config_accepts_custom_correlation_header_name() -> None:
    """A valid non-default header name is accepted and preserved."""
    config = OpenAICompatibleLLMConfig(
        base_url=_BASE_URL,
        api_key=_API_KEY,
        correlation_header_name="X-Trace-ID",
    )

    assert config.correlation_header_name == "X-Trace-ID", (
        "the configured correlation header name must be preserved"
    )


def test_default_correlation_header_name_matches_seam() -> None:
    """The adapter default follows the seam's default header constant."""
    from episodic.request_correlation import DEFAULT_CORRELATION_HEADER_NAME

    config = OpenAICompatibleLLMConfig(base_url=_BASE_URL, api_key=_API_KEY)

    assert config.correlation_header_name == DEFAULT_CORRELATION_HEADER_NAME, (
        "the adapter default must match the request-correlation seam"
    )


@pytest.mark.asyncio
async def test_owned_client_returns_successful_response(
    openai_request_builder: _OpenAIRequestBuilder,
    openai_json_response: _OpenAIJsonResponseBuilder,
) -> None:
    """The owned correlated client still returns a normalized response."""
    transport = httpx.MockTransport(
        lambda _request: openai_json_response(_success_payload())
    )
    adapter = _owned_adapter(transport)
    try:
        response = await adapter.generate(openai_request_builder())
    finally:
        await adapter.aclose()

    assert response.text == "Draft intro copy.", (
        "the owned client must preserve response normalization"
    )

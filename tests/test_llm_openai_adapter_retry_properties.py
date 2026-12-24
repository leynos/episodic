"""Property tests for the adapter's retry telemetry.

A generated script decides how each provider attempt ends. A small model of the
retry contract then predicts how many attempts are made and what the
``llm.provider_retries`` span and the exhaustion counter must report.
"""

import typing as typ

import httpx
import hypothesis.strategies as st
import pytest
from hypothesis import HealthCheck, given, settings

from episodic.llm import LLMProviderResponseError, LLMTransientProviderError
from episodic.observability import RecordingTracer
from tests.llm_observability_support import RecordingMetrics

if typ.TYPE_CHECKING:
    from openai_test_types import (
        _OpenAIAdapterFactory,
        _OpenAIJsonResponseBuilder,
        _OpenAIRequestBuilder,
    )
else:  # pragma: no cover - runtime aliases for evaluated test annotations.
    type _OpenAIAdapterFactory = object
    type _OpenAIJsonResponseBuilder = object
    type _OpenAIRequestBuilder = object

_SUCCESS_PAYLOAD = {
    "id": "chatcmpl-retries",
    "model": "gpt-4o-mini",
    "choices": [{"message": {"content": "Done."}}],
    "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
}
# How an attempt ends, and the failure category that it must be given.
_TRANSIENT = {
    "timeout": "provider.timeout",
    "connect": "provider.transient",
    "429": "provider.transient",
    "503": "provider.transient",
}
_FINAL = {"200": None, "400": "provider.response_invalid"}
_ENDINGS = st.sampled_from([*_TRANSIENT, *_FINAL])


def _expected_attempts(script: list[str]) -> list[str]:
    """Return the attempts made: up to and including the first final ending."""
    final = next((i for i, ending in enumerate(script) if ending in _FINAL), None)
    return script if final is None else script[: final + 1]


@pytest.mark.asyncio
@pytest.mark.hypothesis
@given(script=st.lists(_ENDINGS, min_size=1, max_size=4))
@settings(
    max_examples=100,
    deadline=None,
    # The fixtures return stateless builders, so sharing them is safe.
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
async def test_retry_telemetry_matches_the_attempts_made(
    openai_adapter_factory: _OpenAIAdapterFactory,
    openai_json_response: _OpenAIJsonResponseBuilder,
    openai_request_builder: _OpenAIRequestBuilder,
    script: list[str],
) -> None:
    """The span reports the final ending, and only exhaustion is counted."""
    remaining = iter(script)

    def handler(request: httpx.Request) -> httpx.Response:
        """End this attempt as the script says."""
        match next(remaining):
            case "timeout":
                msg = "timed out"
                raise httpx.ReadTimeout(msg, request=request)
            case "connect":
                msg = "connect failed"
                raise httpx.ConnectError(msg, request=request)
            case status:
                return openai_json_response(_SUCCESS_PAYLOAD, int(status))

    tracer, metrics = RecordingTracer(), RecordingMetrics()
    attempts = _expected_attempts(script)
    category = {**_TRANSIENT, **_FINAL}[attempts[-1]]
    async with openai_adapter_factory(
        transport=httpx.MockTransport(handler),
        max_attempts=len(script),
        retry_delay_seconds=0,
        tracer=tracer,
        metrics=metrics,
    ) as adapter:
        match attempts[-1]:
            case "200":
                outcome = "success"
                await adapter.generate(openai_request_builder())
            case "400":
                outcome = "error"
                with pytest.raises(LLMProviderResponseError):
                    await adapter.generate(openai_request_builder())
            case _:
                outcome = "exhausted"
                with pytest.raises(LLMTransientProviderError):
                    await adapter.generate(openai_request_builder())

    expected = {"operation": "chat_completions", "outcome": outcome}
    if category is not None:
        expected["failure_category"] = category
    names = [span.name for span in tracer.spans]
    assert names.count("llm.provider_request") == len(attempts), (script, names)
    assert names.count("llm.provider_retries") == 1, (script, names)
    assert tracer.spans[0].attributes == expected, (script, tracer.spans[0])
    assert all(span.is_completed for span in tracer.spans), "expected closed spans"
    exhausted = [
        labels
        for name, labels in metrics.counters
        if name == "openai_adapter.retries_exhausted"
    ]
    assert exhausted == (
        [{"operation": "chat_completions", "failure_category": category}]
        if outcome == "exhausted"
        else []
    ), (script, metrics.counters)

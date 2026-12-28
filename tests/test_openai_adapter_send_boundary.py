"""Send-boundary deadline admission tests for the OpenAI-compatible adapter."""

import typing as typ

import httpx
import pytest

from episodic.canonical.execution_deadline import ExecutionDeadline
from episodic.llm import LLMDeadlineExceededError, LLMRequest
from episodic.llm.openai_adapter import (
    OpenAICompatibleLLMAdapter,
    OpenAICompatibleLLMConfig,
    OpenAICompatibleLLMRuntime,
)
from episodic.llm.openai_api.attempt import PROVIDER_START_HEADROOM_SECONDS
from tests.test_openai_adapter_deadline import (
    _BASE_URL,
    _CountingTransport,
    _FakeClock,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class _AdvancingSpan:
    """Span handle that advances a fake clock when instrumentation starts."""

    def __init__(self, clock: _FakeClock, advance_seconds: float) -> None:
        """Store the clock and the delay the span represents."""
        self._clock = clock
        self._advance_seconds = advance_seconds

    def __enter__(self) -> typ.Self:
        """Advance the fake clock and return the entered span."""
        self._clock.advance(self._advance_seconds)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object,
    ) -> bool:
        """Complete the span without suppressing exceptions."""
        del exc_type, exc_value, traceback
        return False

    def set_attribute(self, name: str, value: str) -> None:
        """Ignore bounded span attributes in the test double."""
        del name, value


class _AdvancingTracer:
    """Tracer whose provider-request instrumentation consumes deadline time."""

    def __init__(self, clock: _FakeClock, advance_seconds: float) -> None:
        """Store the clock and the instrumentation delay."""
        self._clock = clock
        self._advance_seconds = advance_seconds

    def start_span(
        self,
        name: str,
        *,
        attributes: cabc.Mapping[str, str],
    ) -> _AdvancingSpan:
        """Start a span that advances the fake clock for provider requests."""
        del attributes
        delay = self._advance_seconds if name == "llm.provider_request" else 0.0
        return _AdvancingSpan(self._clock, delay)


@pytest.mark.asyncio
async def test_delay_between_admission_and_send_refuses_before_post() -> None:
    """Instrumentation that consumes the deadline headroom blocks the POST."""
    clock = _FakeClock()
    transport = _CountingTransport(clock)
    timeout_seconds = 10.0
    deadline = ExecutionDeadline(
        expires_at=(
            clock.monotonic_seconds()
            + timeout_seconds
            + PROVIDER_START_HEADROOM_SECONDS
            + 1.0
        ),
        clock=clock,
    )
    request = LLMRequest(
        model="gpt-4o-mini",
        prompt="Draft the episode opener.",
        deadline=deadline,
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(transport.handler),
        base_url=_BASE_URL,
    ) as client:
        adapter = OpenAICompatibleLLMAdapter(
            config=OpenAICompatibleLLMConfig(
                base_url=_BASE_URL,
                api_key="test-key",
                max_attempts=2,
                retry_delay_seconds=0.0,
                timeout_seconds=timeout_seconds,
            ),
            client=client,
            runtime=OpenAICompatibleLLMRuntime(
                clock=clock,
                tracer=_AdvancingTracer(clock, advance_seconds=1.5),
            ),
        )
        with pytest.raises(LLMDeadlineExceededError):
            await adapter.generate(request)

    assert transport.requests == 0, transport.requests

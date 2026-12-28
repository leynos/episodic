"""Property and live-provider deadline tests for the OpenAI adapter."""

import asyncio
import dataclasses as dc
import typing as typ

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from episodic.canonical.execution_deadline import ExecutionDeadline
from episodic.llm import (
    LLMDeadlineExceededError,
    LLMRequest,
    LLMTransientProviderError,
)
from episodic.llm.openai_adapter import (
    OpenAICompatibleLLMAdapter,
    OpenAICompatibleLLMConfig,
)
from episodic.llm.openai_api.attempt import PROVIDER_START_HEADROOM_SECONDS
from tests.steps.generation_orchestration_vidaimock import (
    write_provider_config,
    write_response_template,
)
from tests.steps.vidaimock_executable import resolve_vidaimock_executable
from tests.steps.vidaimock_harness import (
    VidaiMockLaunch,
    start_vidaimock,
    terminate_process_gracefully,
)
from tests.test_openai_adapter_deadline import (
    _CountingTransport,
    _FakeClock,
    _generate_with_transport,
)

if typ.TYPE_CHECKING:
    from pathlib import Path


@settings(deadline=None)
@given(
    timeout_seconds=st.floats(min_value=0.1, max_value=10.0, allow_nan=False),
    max_attempts=st.integers(min_value=1, max_value=5),
    remaining_at_start=st.floats(min_value=0.0, max_value=50.0, allow_nan=False),
    advance_per_request=st.floats(min_value=0.0, max_value=15.0, allow_nan=False),
)
def test_adapter_sends_exactly_the_admitted_attempts(
    timeout_seconds: float,
    max_attempts: int,
    remaining_at_start: float,
    advance_per_request: float,
) -> None:
    """The transport sees exactly the attempts admitted at their start time."""
    expires_at = remaining_at_start
    now = 0.0
    expected_requests = 0
    for _ in range(max_attempts):
        if expires_at - now >= timeout_seconds + PROVIDER_START_HEADROOM_SECONDS:
            expected_requests += 1
            now += advance_per_request
        else:
            break

    clock = _FakeClock()
    transport = _CountingTransport(clock, advance_on_request=advance_per_request)
    deadline = ExecutionDeadline(expires_at=expires_at, clock=clock)

    result, requests = asyncio.run(
        _generate_with_transport(
            transport,
            clock,
            timeout_seconds=timeout_seconds,
            max_attempts=max_attempts,
            deadline=deadline,
        )
    )

    assert requests == expected_requests, requests
    if expected_requests == max_attempts:
        assert isinstance(result, LLMTransientProviderError), result
    else:
        assert isinstance(result, LLMDeadlineExceededError), result


def test_adapter_deadline_against_vidai_mock_latency(
    tmp_path: Path,
) -> None:
    """A live slow provider is refused before an unaffordable attempt starts."""
    provider_dir = tmp_path / "providers"
    template_dir = tmp_path / "templates" / "orchestration"
    provider_dir.mkdir(parents=True)
    template_dir.mkdir(parents=True)
    write_provider_config(provider_dir)
    write_response_template(template_dir)

    server = start_vidaimock(
        VidaiMockLaunch(
            executable=resolve_vidaimock_executable(),
            config_dir=tmp_path,
            label="adapter deadline latency scenario",
            latency_ms=150,
        )
    )
    try:
        clock = _FakeClock()
        request = LLMRequest(
            model="gpt-4o-mini",
            prompt="Draft the episode opener.",
            deadline=ExecutionDeadline(
                expires_at=clock.monotonic_seconds() + 2.0,
                clock=clock,
            ),
        )

        async def _exercise() -> None:
            """Prove the refusal, then admit the request with more time."""
            async with OpenAICompatibleLLMAdapter(
                config=OpenAICompatibleLLMConfig(
                    base_url=server.base_url,
                    api_key="test-key",
                    timeout_seconds=5.0,
                    max_attempts=1,
                    retry_delay_seconds=0.0,
                ),
            ) as adapter:
                with pytest.raises(LLMDeadlineExceededError):
                    await adapter.generate(request)
                admitted = dc.replace(
                    request,
                    deadline=ExecutionDeadline(
                        expires_at=clock.monotonic_seconds() + 30.0,
                        clock=clock,
                    ),
                )
                response = await adapter.generate(admitted)
                assert response.text, response

        asyncio.run(_exercise())
    finally:
        terminate_process_gracefully(server.process, server.stderr_file)

"""Provider deadline refusal tests for the OpenAI-compatible adapter."""

import asyncio
import dataclasses as dc
import typing as typ
import uuid

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from episodic.canonical.execution_deadline import ExecutionDeadline
from episodic.canonical.generation_graph_ports import (
    ContentGenerationRequest,
    EvaluationSubject,
    QualityEvaluation,
    QualityEvaluatorSet,
)
from episodic.canonical.generation_quality import QualityMode
from episodic.canonical.generation_routing import QualityVerdict
from episodic.llm import (
    LLMDeadlineExceededError,
    LLMRequest,
    LLMTransientProviderError,
)
from episodic.llm.openai_adapter import (
    OpenAICompatibleLLMAdapter,
    OpenAICompatibleLLMConfig,
    OpenAICompatibleLLMRuntime,
)
from episodic.observability import NoopValueMetrics, PerfCounterClock
from episodic.orchestration.content_generation import (
    LangGraphContentGenerationGraph,
)
from tests._content_graph_fakes import SUBJECT, RecordingSteps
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

if typ.TYPE_CHECKING:
    from pathlib import Path

_BASE_URL = "https://example.test/v1"
_SUCCESS_PAYLOAD: dict[str, object] = {
    "id": "chatcmpl-deadline",
    "model": "gpt-4o-mini",
    "choices": [{"message": {"content": "Recovered."}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
}


@dc.dataclass
class _FakeClock:
    """Controllable monotonic clock shared by deadlines and the adapter."""

    now: float = 0.0

    def monotonic_seconds(self) -> float:
        """Return the current fake monotonic reading."""
        return self.now

    def advance(self, seconds: float) -> None:
        """Move the fake monotonic reading forward."""
        self.now += seconds


class _CountingTransport:
    """HTTP transport that counts requests and can advance a fake clock."""

    def __init__(
        self,
        clock: _FakeClock,
        *,
        advance_on_request: float = 0.0,
        cancel_on_first: bool = False,
        transient_until_success: bool = False,
    ) -> None:
        """Store the clock, per-request advance, and scripted outcomes."""
        self.clock = clock
        self.advance_on_request = advance_on_request
        self.cancel_on_first = cancel_on_first
        self.transient_until_success = transient_until_success
        self.requests = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        """Advance the clock and return the scripted response."""
        del request
        self.requests += 1
        self.clock.advance(self.advance_on_request)
        if self.cancel_on_first and self.requests == 1:
            raise asyncio.CancelledError
        if self.transient_until_success and self.requests == 1:
            return _json_response(
                {"error": {"message": "rate limited"}},
                status_code=429,
            )
        if self.transient_until_success:
            return _json_response(_SUCCESS_PAYLOAD, status_code=200)
        return _json_response(
            {"error": {"message": "rate limited"}},
            status_code=429,
        )


def _json_response(payload: dict[str, object], *, status_code: int) -> httpx.Response:
    """Return a JSON response carrying the supplied payload."""
    import json

    return httpx.Response(
        status_code=status_code,
        headers={"content-type": "application/json"},
        content=json.dumps(payload).encode("utf-8"),
    )


def _build_adapter(
    client: httpx.AsyncClient,
    *,
    clock: _FakeClock,
    timeout_seconds: float,
    max_attempts: int = 3,
) -> OpenAICompatibleLLMAdapter:
    """Build an adapter over a caller-owned client and fake clock."""
    return OpenAICompatibleLLMAdapter(
        config=OpenAICompatibleLLMConfig(
            base_url=_BASE_URL,
            api_key="test-key",
            max_attempts=max_attempts,
            retry_delay_seconds=0.0,
            timeout_seconds=timeout_seconds,
        ),
        client=client,
        runtime=OpenAICompatibleLLMRuntime(clock=clock),
    )


async def _generate_with_transport(
    transport: _CountingTransport,
    clock: _FakeClock,
    *,
    timeout_seconds: float,
    max_attempts: int = 3,
    deadline: ExecutionDeadline | None = None,
) -> tuple[typ.Any, int]:
    """Run one adapter request and return its result or exception."""
    request = LLMRequest(
        model="gpt-4o-mini",
        prompt="Draft the episode opener.",
        deadline=deadline,
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(transport.handler),
        base_url=_BASE_URL,
    ) as client:
        adapter = _build_adapter(
            client,
            clock=clock,
            timeout_seconds=timeout_seconds,
            max_attempts=max_attempts,
        )
        try:
            response = await adapter.generate(request)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - the test inspects the exception.
            return exc, transport.requests
    return response, transport.requests


@pytest.mark.asyncio
async def test_request_without_deadline_retries_unchanged() -> None:
    """A request with no deadline keeps the existing retry behaviour."""
    clock = _FakeClock()
    transport = _CountingTransport(clock, transient_until_success=True)

    result, requests = await _generate_with_transport(
        transport,
        clock,
        timeout_seconds=10.0,
        max_attempts=2,
    )

    assert requests == 2
    assert getattr(result, "text", None) == "Recovered."


@pytest.mark.asyncio
async def test_first_attempt_that_does_not_fit_sends_no_request() -> None:
    """A deadline shorter than the timeout refuses the first attempt."""
    clock = _FakeClock()
    transport = _CountingTransport(clock)
    deadline = ExecutionDeadline(
        expires_at=clock.monotonic_seconds() + 9.0,
        clock=clock,
    )

    result, requests = await _generate_with_transport(
        transport,
        clock,
        timeout_seconds=10.0,
        deadline=deadline,
    )

    assert requests == 0
    assert isinstance(result, LLMDeadlineExceededError)
    assert result.__cause__ is None


@pytest.mark.asyncio
async def test_retry_that_does_not_fit_is_refused_and_chained() -> None:
    """A retry that no longer fits raises from the previous transient error."""
    clock = _FakeClock()
    transport = _CountingTransport(clock, advance_on_request=6.0)
    deadline = ExecutionDeadline(
        expires_at=clock.monotonic_seconds() + 15.0,
        clock=clock,
    )

    result, requests = await _generate_with_transport(
        transport,
        clock,
        timeout_seconds=10.0,
        max_attempts=3,
        deadline=deadline,
    )

    assert requests == 1
    assert isinstance(result, LLMDeadlineExceededError)
    assert isinstance(result.__cause__, LLMTransientProviderError)


@pytest.mark.asyncio
async def test_ignored_cancellation_does_not_restart_after_deadline() -> None:
    """A caller that swallows CancelledError cannot start a later attempt."""
    clock = _FakeClock()
    transport = _CountingTransport(clock, advance_on_request=10.0, cancel_on_first=True)
    deadline = ExecutionDeadline(
        expires_at=clock.monotonic_seconds() + 10.0,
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
        adapter = _build_adapter(
            client,
            clock=clock,
            timeout_seconds=10.0,
            max_attempts=2,
        )
        with pytest.raises(asyncio.CancelledError):
            await adapter.generate(request)
        assert transport.requests == 1
        with pytest.raises(LLMDeadlineExceededError):
            await adapter.generate(request)
    assert transport.requests == 1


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
        if expires_at - now >= timeout_seconds:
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

    assert requests == expected_requests
    if expected_requests == max_attempts:
        assert isinstance(result, LLMTransientProviderError)
    else:
        assert isinstance(result, LLMDeadlineExceededError)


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
                assert response.text

        asyncio.run(_exercise())
    finally:
        terminate_process_gracefully(server.process, server.stderr_file)


class _NeverStartEvaluator:
    """Evaluator that records whether it was started."""

    def __init__(self) -> None:
        """Start with no recorded starts."""
        self.starts: list[str] = []

    @property
    def name(self) -> str:
        """Stable slug of the evaluator."""
        return "never-start"

    async def evaluate(self, subject: EvaluationSubject) -> QualityEvaluation:
        """Record a start and report a pass."""
        del subject
        self.starts.append(self.name)
        return QualityEvaluation(self.name, QualityVerdict.PASSED)


def test_evaluator_that_cannot_finish_is_not_started() -> None:
    """An evaluator whose timeout does not fit the deadline is refused."""
    clock = _FakeClock()
    deadline = ExecutionDeadline(
        expires_at=clock.monotonic_seconds() + 0.5,
        clock=clock,
    )
    evaluator = _NeverStartEvaluator()
    graph = LangGraphContentGenerationGraph(
        QualityEvaluatorSet(
            (evaluator,),
            evaluator_timeout_seconds=5.0,
        ),
        metrics=NoopValueMetrics(),
        monotonic_clock=PerfCounterClock(),
    )
    steps = RecordingSteps(subject=dc.replace(SUBJECT, deadline=deadline))

    async def _run() -> None:
        await graph.run(
            ContentGenerationRequest(
                run_id=uuid.uuid4(),
                quality_mode=QualityMode.QA_GATED,
                deadline=deadline,
            ),
            steps=steps,
        )

    with pytest.raises(LLMDeadlineExceededError):
        asyncio.run(_run())

    assert evaluator.starts == [], evaluator.starts
    assert "begin_evaluation" in steps.step_names()

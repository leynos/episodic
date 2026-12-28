"""Provider deadline refusal tests for the OpenAI-compatible adapter."""

import asyncio
import dataclasses as dc
import json
import typing as typ
import uuid

import httpx
import pytest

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
from episodic.llm.openai_api.attempt import PROVIDER_START_HEADROOM_SECONDS
from episodic.observability import NoopValueMetrics, PerfCounterClock
from episodic.orchestration.content_generation import (
    LangGraphContentGenerationGraph,
)
from tests._content_graph_fakes import SUBJECT, RecordingSteps

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_BASE_URL = "https://example.test/v1"
_SUCCESS_PAYLOAD: dict[str, object] = {
    "id": "chatcmpl-deadline",
    "model": "gpt-4o-mini",
    "choices": [{"message": {"content": "Recovered."}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
}


@dc.dataclass(slots=True)
class _FakeClock:
    """Controllable monotonic clock shared by deadlines and the adapter."""

    now: float = 0.0

    def monotonic_seconds(self) -> float:
        """Return the current fake monotonic reading."""
        return float(self.now)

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


class _GenerateOptions(typ.TypedDict, total=False):
    """Options accepted by :func:`_generate_with_transport`."""

    timeout_seconds: typ.Required[float]
    max_attempts: int
    deadline: ExecutionDeadline | None


async def _generate_with_transport(
    transport: _CountingTransport,
    clock: _FakeClock,
    **options: typ.Unpack[_GenerateOptions],
) -> tuple[typ.Any, int]:
    """Run one adapter request and return its result or exception."""
    timeout_seconds = options["timeout_seconds"]
    request = LLMRequest(
        model="gpt-4o-mini",
        prompt="Draft the episode opener.",
        deadline=options.get("deadline"),
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(transport.handler),
        base_url=_BASE_URL,
    ) as client:
        adapter = _build_adapter(
            client,
            clock=clock,
            timeout_seconds=timeout_seconds,
            max_attempts=options.get("max_attempts", 3),
        )
        try:
            response = await adapter.generate(request)
        except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - the test inspects the exception.
            return exc, transport.requests
    return response, transport.requests


async def _run_deadline_refusal(
    clock: _FakeClock,
    transport: _CountingTransport,
    *,
    expires_in: float,
    max_attempts: int = 3,
) -> tuple[typ.Any, int]:
    """Run one request whose deadline is set relative to the fake clock."""
    deadline = ExecutionDeadline(
        expires_at=clock.monotonic_seconds() + expires_in,
        clock=clock,
    )
    return await _generate_with_transport(
        transport,
        clock,
        timeout_seconds=10.0,
        max_attempts=max_attempts,
        deadline=deadline,
    )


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

    assert requests == 2, requests
    assert getattr(result, "text", None) == "Recovered.", result


@pytest.mark.asyncio
async def test_first_attempt_that_does_not_fit_sends_no_request() -> None:
    """A deadline shorter than the timeout refuses the first attempt."""
    clock = _FakeClock()
    transport = _CountingTransport(clock)

    result, requests = await _run_deadline_refusal(
        clock,
        transport,
        expires_in=9.0,
    )

    assert requests == 0, requests
    assert isinstance(result, LLMDeadlineExceededError), result
    assert result.__cause__ is None, result.__cause__


@pytest.mark.asyncio
async def test_retry_that_does_not_fit_is_refused_and_chained() -> None:
    """A retry that no longer fits raises from the previous transient error."""
    clock = _FakeClock()
    transport = _CountingTransport(clock, advance_on_request=6.0)

    result, requests = await _run_deadline_refusal(
        clock,
        transport,
        expires_in=15.0,
    )

    assert requests == 1, requests
    assert isinstance(result, LLMDeadlineExceededError), result
    assert isinstance(result.__cause__, LLMTransientProviderError), result.__cause__


@pytest.mark.asyncio
async def test_slow_stream_is_bounded_by_total_attempt_timeout() -> None:
    """A chunked response cannot outlive the total per-attempt timeout."""
    body = json.dumps(_SUCCESS_PAYLOAD).encode("utf-8")
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        """Return a response that streams slowly but within phase timeouts."""
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=_SlowStream(body, chunks=10, delay=0.02),
        )

    clock = _FakeClock()
    request = LLMRequest(
        model="gpt-4o-mini",
        prompt="Draft the episode opener.",
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle),
        base_url=_BASE_URL,
    ) as client:
        adapter = _build_adapter(
            client,
            clock=clock,
            timeout_seconds=0.05,
            max_attempts=1,
        )
        with pytest.raises(LLMTransientProviderError):
            await adapter.generate(request)

    assert len(requests) == 1, requests


class _SlowStream(httpx.AsyncByteStream):
    """Async byte stream that sends chunks below the per-phase timeout."""

    def __init__(self, body: bytes, *, chunks: int, delay: float) -> None:
        """Split the body into chunks and record the inter-chunk delay."""
        size = max(1, len(body) // chunks)
        self._chunks = tuple(
            body[index : index + size] for index in range(0, len(body), size)
        )
        self._delay = delay

    async def __aiter__(self) -> cabc.AsyncIterator[bytes]:
        """Yield chunks slowly enough to exceed a total attempt budget."""
        for chunk in self._chunks:
            await asyncio.sleep(self._delay)
            yield chunk

    async def aclose(self) -> None:
        """Release no resources."""


@pytest.mark.asyncio
async def test_ignored_cancellation_does_not_restart_after_deadline() -> None:
    """A caller that swallows CancelledError cannot start a later attempt."""
    clock = _FakeClock()
    transport = _CountingTransport(clock, advance_on_request=10.0, cancel_on_first=True)
    deadline = ExecutionDeadline(
        expires_at=(clock.monotonic_seconds() + 10.0 + PROVIDER_START_HEADROOM_SECONDS),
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
        assert transport.requests == 1, transport.requests
        with pytest.raises(LLMDeadlineExceededError):
            await adapter.generate(request)
    assert transport.requests == 1, transport.requests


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
        """Run the graph once with the evaluator that cannot finish."""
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

    assert not evaluator.starts, evaluator.starts
    assert "begin_evaluation" in steps.step_names(), steps.step_names()

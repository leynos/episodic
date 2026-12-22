"""Shared fixtures for OpenAI-compatible LLM adapter tests.

The helpers in this module build representative `LLMRequest` objects, mock
provider responses, invalid configs, and configured adapter instances. Adapter
test modules reuse them to keep transport setup and config construction
consistent while focusing each test file on one behavioural concern.
"""

import contextlib
import json
import typing as typ

import httpx
import pytest

from episodic.llm import LLMProviderOperation, LLMRequest, LLMTokenBudget
from episodic.llm.openai_adapter import (
    OpenAICompatibleLLMAdapter,
    OpenAICompatibleLLMConfig,
    OpenAICompatibleLLMRuntime,
)
from episodic.logging import LoggerHandle, LogLevel
from episodic.observability import NoopMetrics, NoopTracer, PerfCounterClock

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.observability import (
        MetricsPort,
        MonotonicClockPort,
        TracerPort,
    )
    from openai_test_types import (
        _OpenAIAdapterFactory,
        _OpenAIInvalidConfigBuilder,
        _OpenAIJsonResponseBuilder,
        _OpenAILogSpy,
        _OpenAIRequestBuilder,
    )

_OPENAI_TEST_BASE_URL = "https://example.test/v1"
_OPENAI_TEST_API_KEY = "test-key"


class _OpenAIAdapterLogSpy:
    """Collect structured OpenAI adapter error log payloads."""

    def __init__(self) -> None:
        """Initialise an empty message list."""
        self.messages: list[str] = []

    def log(
        self,
        level: int | LogLevel,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Record one ERROR-level log message."""
        del exc_info, stack_info
        assert level == 40, "OpenAI adapter failures must be ERROR logs"
        self.messages += [message]


@pytest.fixture
def openai_log_spy() -> cabc.Generator[_OpenAILogSpy]:
    """Capture OpenAI adapter structured error logs via ContextVar isolation.

    Uses ``_log_override`` to redirect log output within the current Python
    context only. No xdist grouping or serialisation is required.

    Yields
    ------
    _OpenAILogSpy
        The log spy produced for the current fixture iteration.
    """
    from episodic.llm.openai_api import utils as openai_utils

    spy = _OpenAIAdapterLogSpy()
    token = openai_utils._log_override.set(LoggerHandle(spy))
    yield spy
    openai_utils._log_override.reset(token)


@pytest.fixture
def openai_request_builder() -> _OpenAIRequestBuilder:
    """Build representative OpenAI-adapter requests for unit tests."""

    def _build_request(
        *,
        operation: str | LLMProviderOperation = "chat_completions",
        prompt: str = "Draft the episode opener.",
    ) -> LLMRequest:
        """Build an LLM request with a fixed model and token budget.

        Returns
        -------
        LLMRequest
            Request for the given provider operation and prompt.
        """
        return LLMRequest(
            model="gpt-4o-mini",
            prompt=prompt,
            system_prompt="Keep the output factual and concise.",
            provider_operation=operation,
            token_budget=LLMTokenBudget(
                max_input_tokens=400,
                max_output_tokens=200,
                max_total_tokens=500,
            ),
        )

    return _build_request


@pytest.fixture
def openai_json_response() -> _OpenAIJsonResponseBuilder:
    """Build JSON HTTPX responses for OpenAI-adapter tests."""

    def _json_response(
        payload: dict[str, object],
        status_code: int = 200,
    ) -> httpx.Response:
        """Return an HTTPX response carrying the payload as JSON.

        Returns
        -------
        httpx.Response
            Response with a JSON content type and encoded payload.
        """
        return httpx.Response(
            status_code=status_code,
            headers={"content-type": "application/json"},
            content=json.dumps(payload).encode("utf-8"),
        )

    return _json_response


@pytest.fixture
def openai_invalid_config_builder() -> _OpenAIInvalidConfigBuilder:
    """Build invalid OpenAI adapter configs for parametrized tests."""

    def _build_invalid_config(
        config_kwargs: dict[str, object],
    ) -> OpenAICompatibleLLMConfig:
        """Build an OpenAI config from overrides, rejecting unknown keys.

        Parameters
        ----------
        config_kwargs : dict[str, object]
            Overrides applied on top of the test defaults.

        Returns
        -------
        OpenAICompatibleLLMConfig
            Config built from the defaults and overrides.

        Raises
        ------
        ValueError
            If ``config_kwargs`` contains an unsupported key.
        """
        allowed_keys = {
            "api_key",
            "base_url",
            "max_attempts",
            "provider_operation",
            "retry_delay_seconds",
            "timeout_seconds",
            "chars_per_token",
        }
        unexpected_keys = set(config_kwargs) - allowed_keys
        if unexpected_keys:
            msg = (
                f"Unsupported OpenAI config override keys: {sorted(unexpected_keys)!r}"
            )
            raise ValueError(msg)
        merged_config = {
            "base_url": _OPENAI_TEST_BASE_URL,
            "api_key": _OPENAI_TEST_API_KEY,
            "timeout_seconds": 30.0,
            **config_kwargs,
        }
        return OpenAICompatibleLLMConfig(
            base_url=typ.cast("str", merged_config["base_url"]),
            api_key=typ.cast("str", merged_config["api_key"]),
            provider_operation=typ.cast(
                "str | LLMProviderOperation",
                merged_config.get("provider_operation", "chat_completions"),
            ),
            timeout_seconds=typ.cast("float", merged_config["timeout_seconds"]),
            max_attempts=typ.cast("int", merged_config.get("max_attempts", 3)),
            retry_delay_seconds=typ.cast(
                "float", merged_config.get("retry_delay_seconds", 0.5)
            ),
            chars_per_token=typ.cast(
                "float", merged_config.get("chars_per_token", 4.0)
            ),
        )

    return _build_invalid_config


@pytest.fixture
def openai_adapter_factory() -> _OpenAIAdapterFactory:
    """Build async context managers yielding configured OpenAI adapters."""

    @contextlib.asynccontextmanager
    async def _build_adapter(  # ruff: ignore[invalid-todo-tag, missing-todo-author]  # pylint: disable=too-many-arguments  # FIXME: https://github.com/leynos/episodic/pull/49 - narrow suppression pending helper signature refactor
        *,
        transport: httpx.AsyncBaseTransport,
        provider_operation: str | LLMProviderOperation = "chat_completions",
        max_attempts: int = 3,
        retry_delay_seconds: float = 0.5,
        timeout_seconds: float = 30.0,
        chars_per_token: float = 4.0,
        tracer: TracerPort | None = None,
        metrics: MetricsPort | None = None,
        clock: MonotonicClockPort | None = None,
    ) -> cabc.AsyncGenerator[OpenAICompatibleLLMAdapter]:
        """Yield an OpenAI adapter bound to an HTTPX client on the transport.

        Yields
        ------
        OpenAICompatibleLLMAdapter
            Adapter configured from the supplied options.
        """
        async with httpx.AsyncClient(
            transport=transport,
            base_url=_OPENAI_TEST_BASE_URL,
        ) as client:
            yield OpenAICompatibleLLMAdapter(
                config=OpenAICompatibleLLMConfig(
                    base_url=_OPENAI_TEST_BASE_URL,
                    api_key=_OPENAI_TEST_API_KEY,
                    provider_operation=provider_operation,
                    max_attempts=max_attempts,
                    retry_delay_seconds=retry_delay_seconds,
                    timeout_seconds=timeout_seconds,
                    chars_per_token=chars_per_token,
                ),
                client=client,
                runtime=OpenAICompatibleLLMRuntime(
                    metrics=NoopMetrics() if metrics is None else metrics,
                    clock=PerfCounterClock() if clock is None else clock,
                    tracer=NoopTracer() if tracer is None else tracer,
                ),
            )

    return _build_adapter

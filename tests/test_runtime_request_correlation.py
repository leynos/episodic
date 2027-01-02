"""Runtime wiring tests for request-correlation settings and warnings."""

import typing as typ

import pytest

from episodic.request_correlation import CorrelationSettings

if typ.TYPE_CHECKING:
    from pathlib import Path

    from episodic.api.dependencies import (
        ApiDependencies,
        ReadinessProbe,
        ShutdownHook,
    )
    from episodic.api.types import UowFactory
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork


@pytest.mark.parametrize(
    ("sources", "expected_warnings"),
    [
        pytest.param((), (), id="empty"),
        pytest.param(("10.0.0.0/8",), ("10.0.0.0/8",), id="broad-range"),
        pytest.param(("0.0.0.0/0",), ("0.0.0.0/0",), id="trust-all"),
        pytest.param(("127.0.0.1",), ("127.0.0.1",), id="loopback-v4"),
        pytest.param(("::1",), ("::1",), id="loopback-v6"),
        pytest.param(("10.0.0.0/16", "192.168.1.1"), (), id="narrow"),
        pytest.param(("2001:db8::/32",), (), id="narrow-v6"),
    ],
)
def test_runtime_warns_for_risky_trusted_sources(
    monkeypatch: pytest.MonkeyPatch,
    sources: tuple[str, ...],
    expected_warnings: tuple[str, ...],
) -> None:
    """Loopback or broader-than-/16 trusted sources log a warning (Risk R2)."""
    from episodic.api import runtime as runtime_module

    warnings: list[tuple[str, object, str]] = []

    def record_warning(
        _logger: object,
        template: str,
        *args: object,
    ) -> None:
        """Capture warnings emitted through the logging port."""
        warnings.append((template, args[0], typ.cast("str", args[1])))

    monkeypatch.setattr(runtime_module, "log_warning", record_warning)
    runtime_module._warn_on_risky_trusted_sources(
        CorrelationSettings(trusted_sources=sources)
    )

    assert tuple(source for _, source, _ in warnings) == expected_warnings, (
        f"expected warnings for {expected_warnings!r}, got {warnings!r}"
    )


class _RuntimeStubs:
    """Provide lightweight runtime stubs and capture forwarded values."""

    def __init__(self) -> None:
        """Initialize empty dependency and warning lists."""
        self.dependencies: list[ApiDependencies] = []
        self.warnings: list[tuple[str, tuple[object, ...]]] = []

    async def _readiness_check(self) -> bool:
        """Report readiness for the stubbed database probe."""
        return True

    async def shutdown_hook(self) -> None:
        """Do nothing during the stubbed shutdown hook."""

    def database_probe(
        self,
        *_args: object,
        **_kwargs: object,
    ) -> tuple[
        "ReadinessProbe",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
        "UowFactory",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
        object,
        "ShutdownHook",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
    ]:
        """Return a lightweight probe in place of a database connection."""
        from episodic.api.dependencies import ReadinessProbe

        return (
            ReadinessProbe(name="database", check=self._readiness_check),
            _unused_uow_factory,
            object,
            self.shutdown_hook,
        )

    def record_warning(
        self,
        _logger: object,
        template: str,
        *args: object,
    ) -> None:
        """Capture warnings emitted through the logging port."""
        self.warnings.append((template, args))

    def capture_app(
        self,
        dependencies: "ApiDependencies",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
    ) -> object:
        """Capture the dependencies and return a placeholder app."""
        self.dependencies.append(dependencies)
        return object()


def _configure_runtime_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
) -> None:
    """Set required environment values for composition-root tests."""
    pricing_directory = tmp_path / "pricing"
    pricing_directory.mkdir()
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.test/episodic")
    monkeypatch.setenv(
        "SOURCE_INTAKE_OBJECT_STORE_ROOT",
        str(tmp_path / "objects"),
    )
    monkeypatch.setenv(
        "PRICING_SNAPSHOT_DIRECTORY",
        str(pricing_directory),
    )
    monkeypatch.setenv("API_AUTHORIZATION_BEARER_TOKEN", "test-token")
    monkeypatch.setenv("API_AUTHORIZATION_PRINCIPAL_ID", "test-principal")
    monkeypatch.setenv("API_CORRELATION_HEADER_NAME", "X-Trace-ID")
    monkeypatch.setenv("API_CORRELATION_TRUSTED_SOURCES", "10.0.0.0/8")
    monkeypatch.setenv("API_CORRELATION_VALIDATE_INCOMING", "false")
    monkeypatch.setenv("API_CORRELATION_ECHO_RESPONSE_HEADER", "false")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


def test_create_app_from_env_forwards_correlation_settings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
) -> None:
    """The composition root passes validated correlation settings to the app."""
    from episodic.api import runtime as runtime_module
    from episodic.observability import NoopTracer, NoopValueMetrics

    _configure_runtime_env(monkeypatch, tmp_path)
    stubs = _RuntimeStubs()
    monkeypatch.setattr(runtime_module, "_build_database_probe", stubs.database_probe)
    monkeypatch.setattr(
        runtime_module,
        "configure_structured_observability",
        lambda _level, **_kwargs: (NoopValueMetrics(), NoopTracer()),
    )
    monkeypatch.setattr(runtime_module, "create_app", stubs.capture_app)
    monkeypatch.setattr(runtime_module, "log_warning", stubs.record_warning)

    runtime_module.create_app_from_env()

    assert len(stubs.dependencies) == 1, (
        "create_app must be called once with dependencies"
    )
    dependencies = stubs.dependencies[0]
    assert dependencies.correlation == CorrelationSettings(
        header_name="X-Trace-ID",
        trusted_sources=("10.0.0.0/8",),
        validate_incoming_ids=False,
        echo_response_header=False,
    ), "create_app_from_env must forward correlation settings into the app"
    assert [args[0] for _, args in stubs.warnings] == ["10.0.0.0/8"], (
        "broad trusted sources must warn at composition-root startup"
    )


@pytest.mark.asyncio
async def test_build_llm_port_forwards_correlation_header_name(
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
) -> None:
    """The composition root passes the configured correlation header to the adapter."""
    from unittest import mock

    from episodic.api import runtime as runtime_module
    from episodic.generation import GenerationSourceLimits
    from episodic.llm.openai_adapter import OpenAICompatibleLLMConfig

    config = runtime_module.RuntimeConfig(
        database_url="postgresql+psycopg://unused",
        source_intake_object_store_root=tmp_path,
        llm_base_url="https://example.test/v1",
        llm_api_key="test-key",
        draft_model="draft-model",
        pricing_snapshot_directory=tmp_path,
        authorization_bearer_token="test-token",  # ruff: ignore[hardcoded-password-argument] - local-only test token.
        authorization_principal_id="runtime-test-principal",
        generation_source_limits=GenerationSourceLimits(),
        correlation=CorrelationSettings(header_name="X-Trace-ID"),
    )
    with mock.patch.object(
        runtime_module,
        "OpenAICompatibleLLMConfig",
        wraps=OpenAICompatibleLLMConfig,
    ) as config_factory:
        adapter = runtime_module._build_llm_port(config)

    assert adapter is not None, "configured provider settings must build an adapter"
    assert config_factory.call_args.kwargs["correlation_header_name"] == "X-Trace-ID", (
        "the adapter must use the configured request-correlation header name"
    )
    await adapter.aclose()


def _unused_uow_factory() -> CanonicalUnitOfWork:
    """Raise if a test accidentally opens a unit of work."""
    msg = "test database probe must not open a unit of work"
    raise AssertionError(msg)

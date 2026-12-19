"""Pricing-discovery settings and startup validation tests."""

import pathlib
import typing as typ

import pytest

from episodic.api import runtime as runtime_module
from episodic.api.pricing_runtime import (
    PricingRuntimeDependencies,
    _build_pricing_runtime,
    _load_pricing_settings,
)
from episodic.api.runtime_config import RuntimeConfig, RuntimeConfigurationError
from episodic.cost.pricing_catalogue._errors import PricingCatalogueError
from episodic.generation import GenerationSourceLimits
from episodic.observability import NoopTracer, NoopValueMetrics


def _config(tmp_path: pathlib.Path) -> RuntimeConfig:
    """Build a minimal runtime configuration for settings tests."""
    return RuntimeConfig(
        database_url="postgresql+psycopg://unused",
        source_intake_object_store_root=tmp_path,
        llm_base_url=None,
        llm_api_key=None,
        draft_model="draft-model",
        pricing_snapshot_directory=tmp_path,
        authorization_bearer_token="token",  # ruff: ignore[hardcoded-password-func-arg]  # Local-only test token.
        authorization_principal_id="principal",
        generation_source_limits=GenerationSourceLimits(),
    )


def _unexpected_session_factory() -> typ.NoReturn:
    """Fail if a settings-error path ever opens a session."""
    msg = "session factory must not be called"
    raise AssertionError(msg)


def test_defaults_match_the_operator_contract() -> None:
    """Unset settings use the documented defaults."""
    settings = _load_pricing_settings({})

    assert settings.bindings_file is None, "bindings are optional"
    assert settings.refresh_interval_seconds == 3600, "refresh default is one hour"
    assert settings.timeout_seconds == 30, "timeout default is thirty seconds"
    assert settings.max_staleness_seconds == 86_400, "staleness default is one day"
    assert settings.max_revisions_per_day == 6, "churn default is six revisions"
    assert settings.ca_bundle is None, "CA bundle is optional"


def test_explicit_settings_are_parsed() -> None:
    """Configured numeric, file, and CA settings parse from strings."""
    settings = _load_pricing_settings({
        "PRICING_EVALUATOR_BINDINGS": "/etc/episodic/bindings.yaml",
        "PRICING_DISCOVERY_REFRESH_SECONDS": "600",
        "PRICING_DISCOVERY_TIMEOUT_SECONDS": "20",
        "PRICING_DISCOVERY_MAX_STALENESS_SECONDS": "1200",
        "PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY": "3",
        "PRICING_DISCOVERY_CA_BUNDLE": "/etc/ssl/private-ca.pem",
    })

    assert settings.bindings_file == pathlib.Path("/etc/episodic/bindings.yaml"), (
        "bindings path must be parsed"
    )
    assert settings.refresh_interval_seconds == 600, "refresh override must parse"
    assert settings.timeout_seconds == 20, "timeout override must parse"
    assert settings.max_staleness_seconds == 1200, "staleness override must parse"
    assert settings.max_revisions_per_day == 3, "revision override must parse"
    assert settings.ca_bundle == pathlib.Path("/etc/ssl/private-ca.pem"), (
        "CA bundle path must be parsed"
    )


@pytest.mark.parametrize(
    ("environment", "fragment"),
    [
        ({"PRICING_DISCOVERY_REFRESH_SECONDS": "0"}, "positive integer"),
        ({"PRICING_DISCOVERY_REFRESH_SECONDS": "abc"}, "positive integer"),
        ({"PRICING_DISCOVERY_TIMEOUT_SECONDS": "-1"}, "positive integer"),
        ({"PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY": "x"}, "positive integer"),
        (
            {
                "PRICING_DISCOVERY_REFRESH_SECONDS": "60",
                "PRICING_DISCOVERY_TIMEOUT_SECONDS": "60",
            },
            "less than",
        ),
        (
            {
                "PRICING_DISCOVERY_REFRESH_SECONDS": "3600",
                "PRICING_DISCOVERY_MAX_STALENESS_SECONDS": "3599",
            },
            "at least",
        ),
    ],
)
def test_invalid_settings_name_the_setting(
    environment: dict[str, str],
    fragment: str,
) -> None:
    """Invalid numbers and contradictory intervals fail start-up."""
    with pytest.raises(RuntimeConfigurationError) as exc_info:
        _load_pricing_settings(environment)

    assert fragment in str(exc_info.value), f"error must mention {fragment!r}"


def test_runtime_policy_wires_operational_settings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Runtime settings must reach RefreshPolicy including operational limits."""
    monkeypatch.delenv("PRICING_EVALUATOR_BINDINGS", raising=False)
    monkeypatch.setenv("PRICING_DISCOVERY_REFRESH_SECONDS", "600")
    monkeypatch.setenv("PRICING_DISCOVERY_TIMEOUT_SECONDS", "20")
    monkeypatch.setenv("PRICING_DISCOVERY_MAX_STALENESS_SECONDS", "1200")
    monkeypatch.setenv("PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY", "3")

    runtime = _build_pricing_runtime(
        _config(tmp_path),
        PricingRuntimeDependencies(
            _unexpected_session_factory,
            NoopValueMetrics(),
            NoopTracer(),
            autostart=False,
        ),
    )

    policy = runtime.refresher._policy
    assert policy.refresh_interval_seconds == 600, "refresh setting must be wired"
    assert policy.discovery_timeout_seconds == 20, "timeout setting must be wired"
    assert policy.max_staleness_seconds == 1200, "staleness setting must be wired"
    assert policy.max_revisions_per_day == 3, "churn setting must be wired"


def test_invalid_settings_fail_runtime_construction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """_build_pricing_runtime validates settings before wiring services."""
    monkeypatch.setenv("PRICING_DISCOVERY_TIMEOUT_SECONDS", "9000")

    with pytest.raises(RuntimeConfigurationError, match="less than"):
        _build_pricing_runtime(
            _config(tmp_path),
            PricingRuntimeDependencies(
                _unexpected_session_factory,
                NoopValueMetrics(),
                NoopTracer(),
                autostart=False,
            ),
        )


def test_missing_bindings_file_fails_with_catalogue_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """A configured but absent bindings file fails startup naming it."""
    missing = tmp_path / "missing-bindings.yaml"
    monkeypatch.setenv("PRICING_EVALUATOR_BINDINGS", str(missing))

    with pytest.raises(PricingCatalogueError) as exc_info:
        _build_pricing_runtime(
            _config(tmp_path),
            PricingRuntimeDependencies(
                _unexpected_session_factory,
                NoopValueMetrics(),
                NoopTracer(),
                autostart=False,
            ),
        )

    assert str(missing) in str(exc_info.value), "error must name the missing file"


def test_bindings_without_an_llm_fail_startup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """PRICING_EVALUATOR_BINDINGS cannot take effect without an LLM."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.test/episodic")
    monkeypatch.setenv("SOURCE_INTAKE_OBJECT_STORE_ROOT", str(tmp_path))
    monkeypatch.setenv("API_AUTHORIZATION_BEARER_TOKEN", "test-token")
    monkeypatch.setenv("API_AUTHORIZATION_PRINCIPAL_ID", "test-principal")
    monkeypatch.setenv("PRICING_SNAPSHOT_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("PRICING_EVALUATOR_BINDINGS", str(tmp_path / "bindings.yaml"))
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    async def check_database() -> bool:  # ruff: ignore[unused-async]  # Replaces the awaited readiness probe.
        """Report a healthy database without connecting."""
        return True

    async def shutdown_database() -> None:
        """Do nothing during teardown."""

    def unit_of_work_factory() -> object:
        """Return a placeholder unit of work."""
        return object()

    probe = runtime_module.ReadinessProbe(name="database", check=check_database)
    monkeypatch.setattr(
        runtime_module,
        "_build_database_probe",
        lambda database_url, *, metrics=None, tracer=None: (
            probe,
            unit_of_work_factory,
            object,
            shutdown_database,
        ),
    )

    with pytest.raises(RuntimeConfigurationError, match="cannot take effect"):
        runtime_module.create_app_from_env()

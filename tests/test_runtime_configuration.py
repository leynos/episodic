"""Focused runtime configuration tests."""

import typing as typ

import pytest

from episodic.api.runtime import RuntimeConfigurationError, _load_runtime_config
from episodic.generation import GenerationSourceLimits

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path


def _base_environment(
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
) -> dict[str, str]:
    """Return the minimal environment that boots the runtime configuration."""
    pricing_directory = tmp_path / "pricing"
    pricing_directory.mkdir(exist_ok=True)
    return {
        "DATABASE_URL": "postgresql://example.test/episodic",
        "SOURCE_INTAKE_OBJECT_STORE_ROOT": str(tmp_path / "objects"),
        "PRICING_SNAPSHOT_DIRECTORY": str(pricing_directory),
        "API_AUTHORIZATION_BEARER_TOKEN": "test-token",
        "API_AUTHORIZATION_PRINCIPAL_ID": "test-principal",
    }


def _assert_runtime_config_rejected(
    tmp_path: Path,
    setting_overrides: cabc.Mapping[str, str],
    expected_error_match: str,
) -> None:
    """Assert that runtime configuration rejects the supplied settings."""
    with pytest.raises(RuntimeConfigurationError, match=expected_error_match):
        _load_runtime_config({**_base_environment(tmp_path), **setting_overrides})


def test_load_runtime_config_uses_configured_pricing_directory(
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
) -> None:
    """Pricing snapshots should be loaded from a validated configured directory."""
    config = _load_runtime_config({
        **_base_environment(tmp_path),
        "GENERATION_MAX_SOURCE_COUNT": "3",
        "GENERATION_MAX_SOURCE_BYTES": "400",
        "GENERATION_MAX_AGGREGATE_SOURCE_BYTES": "800",
        "GENERATION_MAX_NORMALIZED_SOURCE_BYTES": "200",
        "GENERATION_MAX_OUTPUT_TOKENS": "512",
        "GENERATION_MAX_RESPONSE_BYTES": "4096",
    })

    assert config.pricing_snapshot_directory == (tmp_path / "pricing").resolve(), (
        f"expected configured pricing path, got {config.pricing_snapshot_directory}"
    )
    assert config.generation_source_limits.max_source_count == 3, (
        "expected configured source count 3, got "
        f"{config.generation_source_limits.max_source_count}"
    )
    assert config.generation_source_limits.max_source_bytes == 400, (
        "expected configured source bytes 400, got "
        f"{config.generation_source_limits.max_source_bytes}"
    )
    assert config.generation_source_limits.max_aggregate_source_bytes == 800, (
        "expected configured aggregate source bytes 800, got "
        f"{config.generation_source_limits.max_aggregate_source_bytes}"
    )
    assert config.generation_source_limits.max_normalized_source_bytes == 200, (
        "expected configured normalized source bytes 200, got "
        f"{config.generation_source_limits.max_normalized_source_bytes}"
    )
    assert config.generation_max_output_tokens == 512, (
        "expected configured output token limit 512, got "
        f"{config.generation_max_output_tokens}"
    )
    assert config.generation_max_response_bytes == 4096, (
        "expected configured response limit 4096, got "
        f"{config.generation_max_response_bytes}"
    )


def test_load_runtime_config_applies_declared_defaults(
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
) -> None:
    """Optional provider and limit settings fall back to declared defaults."""
    config = _load_runtime_config(_base_environment(tmp_path))

    assert config.draft_model == "gpt-4o-mini", (
        f"expected the default draft model, got {config.draft_model!r}"
    )
    assert config.llm_base_url is None, (
        f"expected no provider base URL by default, got {config.llm_base_url!r}"
    )
    assert config.llm_api_key is None, "expected no provider API key by default"
    assert config.llm_reasoning_effort is None, (
        f"expected no reasoning effort by default, got {config.llm_reasoning_effort!r}"
    )
    assert config.llm_service_tier is None, (
        f"expected no service tier by default, got {config.llm_service_tier!r}"
    )
    expected_limit_parameter = "max_tokens"
    assert config.llm_token_limit_param == expected_limit_parameter, (
        f"expected the default token limit parameter {expected_limit_parameter!r}, got "
        f"{config.llm_token_limit_param!r}"
    )
    assert config.llm_timeout_seconds == pytest.approx(30.0), (
        f"expected the default provider timeout of 30 seconds, got "
        f"{config.llm_timeout_seconds!r}"
    )
    defaults = GenerationSourceLimits()
    assert config.generation_source_limits == defaults, (
        f"expected declared source-limit defaults {defaults!r}, got "
        f"{config.generation_source_limits!r}"
    )
    assert config.generation_max_output_tokens == 4_096, (
        "expected the declared default output-token limit, got "
        f"{config.generation_max_output_tokens}"
    )
    assert config.generation_max_response_bytes == 1_048_576, (
        "expected the declared default response-byte limit, got "
        f"{config.generation_max_response_bytes}"
    )


def test_load_runtime_config_rejects_unpaired_openai_base_url(
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
) -> None:
    """A provider base URL without an API key must fail configuration."""
    _assert_runtime_config_rejected(
        tmp_path,
        {"OPENAI_BASE_URL": "https://api.openai.example/v1"},
        "OPENAI_BASE_URL and OPENAI_API_KEY must be configured together",
    )


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("GENERATION_MAX_SOURCE_COUNT", "0"),
        ("GENERATION_MAX_SOURCE_COUNT", "-1"),
        ("GENERATION_MAX_SOURCE_COUNT", "not-an-integer"),
        ("GENERATION_MAX_OUTPUT_TOKENS", "0"),
        ("GENERATION_MAX_RESPONSE_BYTES", "0"),
    ],
)
def test_load_runtime_config_rejects_invalid_generation_limit(
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
    setting: str,
    value: str,
) -> None:
    """Generation limits must be positive integer runtime settings."""
    _assert_runtime_config_rejected(
        tmp_path,
        {setting: value},
        f"{setting} must be a positive integer",
    )


def test_load_runtime_config_rejects_missing_pricing_directory(
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
) -> None:
    """Pricing configuration should fail before launcher construction."""
    with pytest.raises(RuntimeConfigurationError, match="PRICING_SNAPSHOT_DIRECTORY"):
        _load_runtime_config({
            "DATABASE_URL": "postgresql://example.test/episodic",
            "SOURCE_INTAKE_OBJECT_STORE_ROOT": str(tmp_path / "objects"),
            "PRICING_SNAPSHOT_DIRECTORY": str(tmp_path / "missing"),
        })


@pytest.mark.parametrize(
    "missing_setting",
    ["DATABASE_URL", "SOURCE_INTAKE_OBJECT_STORE_ROOT"],
)
def test_load_runtime_config_failure_does_not_log_success(
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
    missing_setting: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed load must not emit the runtime_config_loaded success line."""
    environment = _base_environment(tmp_path)
    del environment[missing_setting]

    with (
        caplog.at_level("INFO"),
        pytest.raises(RuntimeConfigurationError, match=missing_setting),
    ):
        _load_runtime_config(environment)

    assert "runtime_config_loaded" not in caplog.text, (
        "the success log line must not be emitted for invalid configuration"
    )


def test_load_runtime_config_loads_provider_request_options(
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
) -> None:
    """Configured OPENAI_* request options reach the runtime configuration."""
    config = _load_runtime_config({
        **_base_environment(tmp_path),
        "OPENAI_REASONING_EFFORT": "low",
        "OPENAI_SERVICE_TIER": "flex",
        "OPENAI_TOKEN_LIMIT_PARAM": "max_completion_tokens",
        "OPENAI_TIMEOUT_SECONDS": "600",
    })

    assert config.llm_reasoning_effort == "low", (
        f"expected the configured reasoning effort, got {config.llm_reasoning_effort!r}"
    )
    assert config.llm_service_tier == "flex", (
        f"expected the configured service tier, got {config.llm_service_tier!r}"
    )
    assert config.llm_token_limit_param == "max_completion_tokens", (  # ruff: ignore[hardcoded-password-string] - parameter name, not a secret.
        f"expected the configured token parameter, got {config.llm_token_limit_param!r}"
    )
    assert config.llm_timeout_seconds == pytest.approx(600.0), (
        f"expected the configured timeout, got {config.llm_timeout_seconds!r}"
    )


def test_load_runtime_config_rejects_unknown_token_limit_param(
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
) -> None:
    """Unknown token-limit parameter names fail configuration."""
    _assert_runtime_config_rejected(
        tmp_path,
        {"OPENAI_TOKEN_LIMIT_PARAM": "max_words"},
        "OPENAI_TOKEN_LIMIT_PARAM must be max_tokens or",
    )


@pytest.mark.parametrize("value", ["0", "-3", "abc", "inf", "nan"])
def test_load_runtime_config_rejects_invalid_timeout(
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
    value: str,
) -> None:
    """The provider timeout must be a positive, finite number of seconds."""
    _assert_runtime_config_rejected(
        tmp_path,
        {"OPENAI_TIMEOUT_SECONDS": value},
        "OPENAI_TIMEOUT_SECONDS must be a positive number",
    )


def test_correlation_settings_from_environment(
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
) -> None:
    """API_CORRELATION_* variables populate runtime correlation settings."""
    config = _load_runtime_config({
        **_base_environment(tmp_path),
        "API_CORRELATION_HEADER_NAME": "X-Trace-ID",
        "API_CORRELATION_TRUSTED_SOURCES": "10.0.0.0/8",
        "API_CORRELATION_VALIDATE_INCOMING": "false",
        "API_CORRELATION_ECHO_RESPONSE_HEADER": "false",
    })

    assert config.correlation.header_name == "X-Trace-ID", (
        "configured header name must reach runtime configuration"
    )
    assert config.correlation.trusted_sources == ("10.0.0.0/8",), (
        "configured trusted sources must reach runtime configuration"
    )
    assert config.correlation.validate_incoming_ids is False, (
        "configured incoming-validation flag must reach runtime configuration"
    )
    assert config.correlation.echo_response_header is False, (
        "configured echo flag must reach runtime configuration"
    )


def test_load_runtime_config_defaults_correlation_to_trust_nothing(
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
) -> None:
    """Absent correlation settings default to trusting nothing."""
    config = _load_runtime_config(_base_environment(tmp_path))

    assert config.correlation.header_name == "X-Correlation-ID", (
        "default correlation header name must be X-Correlation-ID"
    )
    assert not config.correlation.trusted_sources, (
        "default trusted sources must be empty"
    )


def test_load_runtime_config_rejects_invalid_correlation_settings(
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
) -> None:
    """Invalid correlation settings fail as a runtime configuration error."""
    _assert_runtime_config_rejected(
        tmp_path,
        {"API_CORRELATION_TRUSTED_SOURCES": "not-an-ip"},
        "request correlation",
    )


def test_load_runtime_config_loads_pricing_discovery_settings(
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
) -> None:
    """Pricing-discovery settings arrive validated on the runtime config."""
    config = _load_runtime_config({
        **_base_environment(tmp_path),
        "PRICING_DISCOVERY_REFRESH_SECONDS": "600",
        "PRICING_DISCOVERY_TIMEOUT_SECONDS": "20",
        "PRICING_DISCOVERY_MAX_STALENESS_SECONDS": "1200",
        "PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY": "3",
    })

    settings = config.pricing_discovery
    assert settings.bindings_file is None, "bindings must remain unset"
    assert settings.refresh_interval_seconds == 600, "refresh must be loaded"
    assert settings.timeout_seconds == 20, "timeout must be loaded"
    assert settings.max_staleness_seconds == 1200, "staleness must be loaded"
    assert settings.max_revisions_per_day == 3, "revision cap must be loaded"
    assert settings.ca_bundle is None, "CA bundle must remain unset"


def test_load_runtime_config_rejects_pricing_bindings_without_llm(
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
) -> None:
    """Binding configurations require an OpenAI-compatible LLM."""
    _assert_runtime_config_rejected(
        tmp_path,
        {"PRICING_EVALUATOR_BINDINGS": str(tmp_path / "bindings.yaml")},
        "PRICING_EVALUATOR_BINDINGS cannot take effect without an LLM",
    )


def test_load_runtime_config_rejects_invalid_pricing_refresh(
    tmp_path: "Path",  # ruff: ignore[quoted-annotation]  # Imported only during type checking.
) -> None:
    """Invalid pricing-discovery intervals fail runtime configuration."""
    _assert_runtime_config_rejected(
        tmp_path,
        {"PRICING_DISCOVERY_REFRESH_SECONDS": "0"},
        "PRICING_DISCOVERY_REFRESH_SECONDS must be a positive integer",
    )

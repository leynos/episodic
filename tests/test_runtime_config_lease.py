"""Configuration-rule tests for the generation-run lease settings."""

import math
import typing as typ

import pytest

import episodic.api.runtime_config as runtime_config_module
from episodic.api.runtime_config import (
    RuntimeConfigurationError,
    _load_runtime_config,
)
from episodic.generation.launcher_deadline import LeaseSettings
from tests.log_record_support import collect_module_log_records, wait_for_message

if typ.TYPE_CHECKING:
    from pathlib import Path


def _base_environment(
    tmp_path: Path,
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


def test_default_lease_and_margin_are_loaded(
    tmp_path: Path,
) -> None:
    """Omitted lease settings fall back to 900 seconds with a 60 second margin."""
    config = _load_runtime_config(_base_environment(tmp_path))

    assert config.generation_run_lease == LeaseSettings(
        lease_seconds=900.0,
        margin_seconds=60.0,
    ), config.generation_run_lease


def test_configured_lease_settings_are_loaded(tmp_path: Path) -> None:
    """Explicit lease and margin settings reach the runtime configuration."""
    config = _load_runtime_config({
        **_base_environment(tmp_path),
        "GENERATION_RUN_LEASE_SECONDS": "2100",
        "GENERATION_RUN_LEASE_MARGIN_SECONDS": "60",
    })

    assert config.generation_run_lease == LeaseSettings(2100.0, 60.0), (
        config.generation_run_lease
    )
    assert math.isclose(config.generation_run_lease.execution_seconds, 2040.0), (
        config.generation_run_lease
    )


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        pytest.param(
            {"GENERATION_RUN_LEASE_SECONDS": "not-a-number"},
            "GENERATION_RUN_LEASE_SECONDS must be a positive number",
            id="lease-not-a-number",
        ),
        pytest.param(
            {"GENERATION_RUN_LEASE_SECONDS": "-5"},
            "GENERATION_RUN_LEASE_SECONDS must be a positive number",
            id="lease-negative",
        ),
        pytest.param(
            {"GENERATION_RUN_LEASE_SECONDS": "0"},
            "GENERATION_RUN_LEASE_SECONDS must be a positive number",
            id="lease-zero",
        ),
        pytest.param(
            {"GENERATION_RUN_LEASE_SECONDS": "inf"},
            "GENERATION_RUN_LEASE_SECONDS must be a positive number",
            id="lease-infinite",
        ),
        pytest.param(
            {"GENERATION_RUN_LEASE_MARGIN_SECONDS": "nan"},
            "GENERATION_RUN_LEASE_MARGIN_SECONDS must be a positive number",
            id="margin-not-finite",
        ),
        pytest.param(
            {
                "GENERATION_RUN_LEASE_SECONDS": "120",
                "GENERATION_RUN_LEASE_MARGIN_SECONDS": "120",
            },
            "positive execution window",
            id="margin-equals-lease",
        ),
        pytest.param(
            {
                "GENERATION_RUN_LEASE_SECONDS": "120",
                "GENERATION_RUN_LEASE_MARGIN_SECONDS": "180",
            },
            "positive execution window",
            id="margin-exceeds-lease",
        ),
        pytest.param(
            {
                "GENERATION_RUN_LEASE_SECONDS": "900",
                "GENERATION_RUN_LEASE_MARGIN_SECONDS": "60",
                "OPENAI_TIMEOUT_SECONDS": "841",
            },
            "OPENAI_TIMEOUT_SECONDS plus the provider start headroom",
            id="provider-attempt-exceeds-window",
        ),
        pytest.param(
            {
                "GENERATION_RUN_LEASE_SECONDS": "900",
                "GENERATION_RUN_LEASE_MARGIN_SECONDS": "60",
                "OPENAI_TIMEOUT_SECONDS": "840",
            },
            "OPENAI_TIMEOUT_SECONDS plus the provider start headroom",
            id="provider-attempt-leaves-no-headroom",
        ),
    ],
)
def test_invalid_lease_configuration_is_rejected(
    tmp_path: Path,
    overrides: dict[str, str],
    expected: str,
) -> None:
    """Every invalid lease combination fails before the service starts."""
    with pytest.raises(RuntimeConfigurationError, match=expected):
        _load_runtime_config({**_base_environment(tmp_path), **overrides})


def test_provider_attempt_with_start_headroom_filling_window_is_accepted(
    tmp_path: Path,
) -> None:
    """A timeout plus the start headroom may equal the execution window."""
    config = _load_runtime_config({
        **_base_environment(tmp_path),
        "GENERATION_RUN_LEASE_SECONDS": "900",
        "GENERATION_RUN_LEASE_MARGIN_SECONDS": "60",
        "OPENAI_TIMEOUT_SECONDS": "839",
    })

    assert math.isclose(config.llm_timeout_seconds, 839.0), config.llm_timeout_seconds


def test_short_retry_schedule_does_not_warn(
    tmp_path: Path,
) -> None:
    """A full retry schedule inside the window logs no lease warning."""
    environment = {
        **_base_environment(tmp_path),
        "GENERATION_RUN_LEASE_SECONDS": "900",
        "GENERATION_RUN_LEASE_MARGIN_SECONDS": "60",
        "OPENAI_TIMEOUT_SECONDS": "279",
    }
    with collect_module_log_records(runtime_config_module) as collector:
        _load_runtime_config(environment)
        matches = wait_for_message(
            collector,
            "provider_retry_schedule_exceeds_lease",
            timeout_seconds=0.2,
        )

    assert matches == [], matches


def test_retry_schedule_that_does_not_fit_warns(
    tmp_path: Path,
) -> None:
    """A retry schedule longer than the window warns but still starts."""
    environment = {
        **_base_environment(tmp_path),
        "GENERATION_RUN_LEASE_SECONDS": "900",
        "GENERATION_RUN_LEASE_MARGIN_SECONDS": "60",
        "OPENAI_TIMEOUT_SECONDS": "280",
    }
    with collect_module_log_records(runtime_config_module) as collector:
        config = _load_runtime_config(environment)
        matches = wait_for_message(
            collector,
            "provider_retry_schedule_exceeds_lease",
            timeout_seconds=5.0,
        )

    assert math.isclose(config.generation_run_lease.execution_seconds, 840.0), (
        config.generation_run_lease
    )
    assert matches, "the lease warning must be logged"

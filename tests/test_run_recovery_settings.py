"""Settings tests for the recovery maintenance command."""

import typing as typ

import pytest

from episodic.maintenance.run_recovery_settings import (
    RecoverySettingsError,
    load_recovery_settings,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_BASE_ENV: dict[str, str] = {
    "DATABASE_URL": "postgresql://unused:unused@127.0.0.1:1/unused",
    "EPISODIC_LOG_LEVEL": "ERROR",
}


def _settings_error(environ: cabc.Mapping[str, str]) -> RecoverySettingsError:
    """Call the settings loader and return its raised settings error."""
    with pytest.raises(RecoverySettingsError) as caught:
        load_recovery_settings(environ)
    return caught.value


def test_settings_require_and_validate_database_url() -> None:
    """Missing or invalid database URLs fail with the setting named."""
    assert "DATABASE_URL" in str(_settings_error({})), str(_settings_error({}))
    assert "DATABASE_URL" in str(
        _settings_error({"DATABASE_URL": "sqlite:///tmp/db.sqlite"})
    ), (
        "expected 'DATABASE_URL' in str(_settings_error({'DATABASE_URL': 'sqlite:///tmp/db.sqlite'}))"
    )
    assert "DATABASE_URL" in str(_settings_error({"DATABASE_URL": "not-a-url"})), (
        "expected 'DATABASE_URL' in str(_settings_error({'DATABASE_URL': 'not-a-url'}))"
    )


def test_settings_default_log_level_and_optional_owner() -> None:
    """The log level defaults to INFO and an unset owner is null."""
    settings = load_recovery_settings({"DATABASE_URL": _BASE_ENV["DATABASE_URL"]})
    assert settings.log_level == "INFO", settings.log_level
    assert settings.owner is None, settings.owner
    settings = load_recovery_settings({
        **_BASE_ENV,
        "GENERATION_RUN_RECOVERY_OWNER": " Platform rota ",
        "EPISODIC_LOG_LEVEL": "debug",
    })
    assert settings.log_level == "DEBUG", settings.log_level
    assert settings.owner == "Platform rota", settings.owner


def test_settings_reject_invalid_log_level() -> None:
    """A mistyped log level is a settings failure."""
    error = _settings_error({**_BASE_ENV, "EPISODIC_LOG_LEVEL": "LOUD"})
    assert "EPISODIC_LOG_LEVEL" in str(error), str(error)


def test_settings_require_existing_pricing_directory() -> None:
    """A missing pricing-snapshot directory fails with the setting named."""
    error = _settings_error({
        **_BASE_ENV,
        "PRICING_SNAPSHOT_DIRECTORY": "does-not-exist",
    })
    assert "PRICING_SNAPSHOT_DIRECTORY" in str(error), str(error)

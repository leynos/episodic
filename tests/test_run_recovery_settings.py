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


def test_alert_settings_defaults_and_environment() -> None:
    """Alerting defaults to log and production, with explicit values trimmed."""
    from episodic.maintenance.run_recovery_settings import (
        DEFAULT_ALERT_ENVIRONMENT,
        DEFAULT_ALERT_PROVIDER,
        DEFAULT_RECOVERY_SCHEDULE,
        load_alert_settings,
    )

    defaults = load_alert_settings({})
    assert defaults.alert_provider == DEFAULT_ALERT_PROVIDER == "log", defaults
    assert defaults.alert_environment == DEFAULT_ALERT_ENVIRONMENT, defaults
    assert defaults.recovery_schedule == DEFAULT_RECOVERY_SCHEDULE, defaults
    assert defaults.sentry_dsn is None, defaults.sentry_dsn

    configured = load_alert_settings({
        "EPISODIC_ALERT_PROVIDER": "sentry",
        "EPISODIC_ALERT_ENVIRONMENT": " staging ",
        "SENTRY_DSN": "https://public@example.invalid/7",
        "GENERATION_RUN_RECOVERY_SCHEDULE": "*/10 * * * *",
    })
    assert configured.alert_provider == "sentry", configured
    assert configured.alert_environment == "staging", configured
    assert configured.recovery_schedule == "*/10 * * * *", configured
    assert configured.sentry_dsn is not None, configured.sentry_dsn
    assert "public" not in repr(configured), repr(configured)


def test_alert_settings_reject_unknown_provider_and_missing_dsn() -> None:
    """Unknown providers and missing or malformed Sentry DSNs are errors."""
    from episodic.maintenance.run_recovery_settings import load_alert_settings

    with pytest.raises(RecoverySettingsError, match="EPISODIC_ALERT_PROVIDER"):
        load_alert_settings({"EPISODIC_ALERT_PROVIDER": "pagerduty"})
    with pytest.raises(RecoverySettingsError, match="SENTRY_DSN"):
        load_alert_settings({"EPISODIC_ALERT_PROVIDER": "sentry"})
    with pytest.raises(RecoverySettingsError, match="SENTRY_DSN"):
        load_alert_settings({
            "EPISODIC_ALERT_PROVIDER": "sentry",
            "SENTRY_DSN": "not-a-valid-dsn",
        })
    # A malformed DSN is ignored when the log provider is selected.
    settings = load_alert_settings({
        "EPISODIC_ALERT_PROVIDER": "log",
        "SENTRY_DSN": "not-a-valid-dsn",
    })
    assert settings.sentry_dsn is None, settings.sentry_dsn

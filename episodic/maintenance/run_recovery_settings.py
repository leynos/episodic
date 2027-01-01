"""Environment settings for the recovery maintenance command."""

import dataclasses as dc
import os
import pathlib  # ruff: ignore[typing-only-standard-library-import] - dataclass annotation is evaluated at runtime.
import typing as typ

from sqlalchemy.exc import ArgumentError

from episodic.alerting.sentry_protocol import SentryConfigurationError, SentryDsn
from episodic.canonical.storage.database_url import normalize_database_urls
from episodic.generation.pricing_snapshot_settings import resolve_pricing_directory
from episodic.logging import LogLevel

if typ.TYPE_CHECKING:
    import collections.abc as cabc

DATABASE_URL_ENV = "DATABASE_URL"
LOG_LEVEL_ENV = "EPISODIC_LOG_LEVEL"
OWNER_ENV = "GENERATION_RUN_RECOVERY_OWNER"
ALERT_PROVIDER_ENV = "EPISODIC_ALERT_PROVIDER"
ALERT_ENVIRONMENT_ENV = "EPISODIC_ALERT_ENVIRONMENT"
SENTRY_DSN_ENV = "SENTRY_DSN"
RECOVERY_SCHEDULE_ENV = "GENERATION_RUN_RECOVERY_SCHEDULE"
DEFAULT_LOG_LEVEL = "INFO"
DEFAULT_ALERT_PROVIDER = "log"
DEFAULT_ALERT_ENVIRONMENT = "production"
DEFAULT_RECOVERY_SCHEDULE = "*/5 * * * *"
_ALERT_PROVIDERS = frozenset({"log", "sentry"})


class RecoverySettingsError(RuntimeError):
    """Raised when maintenance settings are missing or invalid."""


@dc.dataclass(frozen=True, slots=True)
class AlertSettings:
    """Settings needed to construct alerting adapters without a database.

    Attributes
    ----------
    log_level : str
        Validated logging level name.
    alert_provider : str
        Selected provider, either ``log`` or ``sentry``.
    alert_environment : str
        Deployment environment used as the finding scope.
    sentry_dsn : SentryDsn | None
        Parsed Sentry DSN when the provider is Sentry, excluded from repr.
    recovery_schedule : str
        Crontab expression sent with the heartbeat start.
    """

    log_level: str
    alert_provider: str = DEFAULT_ALERT_PROVIDER
    alert_environment: str = DEFAULT_ALERT_ENVIRONMENT
    sentry_dsn: SentryDsn | None = dc.field(default=None, repr=False)
    recovery_schedule: str = DEFAULT_RECOVERY_SCHEDULE


@dc.dataclass(frozen=True, slots=True)
class RecoverySettings:
    """Settings the recovery command reads without provider credentials.

    Attributes
    ----------
    database_url : str
        PostgreSQL connection URL, excluded from representations.
    log_level : str
        Validated logging level name.
    owner : str | None
        Operational owner reported in sweep output, when configured.
    pricing_snapshot_directory : pathlib.Path
        Existing directory holding immutable pricing cards.
    alert_provider : str
        Selected provider, either ``log`` or ``sentry``.
    alert_environment : str
        Deployment environment used as the finding scope.
    sentry_dsn : SentryDsn | None
        Parsed Sentry DSN when the provider is Sentry, excluded from repr.
    recovery_schedule : str
        Crontab expression sent with the heartbeat start.
    """

    database_url: str = dc.field(repr=False)
    log_level: str
    owner: str | None
    pricing_snapshot_directory: pathlib.Path
    alert_provider: str = DEFAULT_ALERT_PROVIDER
    alert_environment: str = DEFAULT_ALERT_ENVIRONMENT
    sentry_dsn: SentryDsn | None = dc.field(default=None, repr=False)
    recovery_schedule: str = DEFAULT_RECOVERY_SCHEDULE


def _stripped_or_default(raw: str | None, default: str) -> str:
    """Return stripped text, or ``default`` when the value is absent or blank."""
    if raw is None:
        return default
    return raw.strip() or default


def _validated_log_level(raw: str | None) -> str:
    """Return a valid logging level, defaulting only when absent."""
    normalized = _stripped_or_default(raw, DEFAULT_LOG_LEVEL).upper()
    if normalized not in LogLevel.__members__:
        msg = f"{LOG_LEVEL_ENV} must name a valid logging level."
        raise RecoverySettingsError(msg)
    return normalized


def _validated_alert_provider(raw: str | None) -> str:
    """Return the selected alert provider, rejecting unknown names."""
    normalized = _stripped_or_default(raw, DEFAULT_ALERT_PROVIDER).lower()
    if normalized not in _ALERT_PROVIDERS:
        msg = f"{ALERT_PROVIDER_ENV} must be one of: log, sentry."
        raise RecoverySettingsError(msg)
    return normalized


def _validated_alert_environment(raw: str | None) -> str:
    """Return the deployment environment, defaulting only when absent."""
    return _stripped_or_default(raw, DEFAULT_ALERT_ENVIRONMENT)


def _validated_schedule(raw: str | None) -> str:
    """Return the heartbeat crontab expression, defaulting when absent."""
    return _stripped_or_default(raw, DEFAULT_RECOVERY_SCHEDULE)


def _validated_sentry_dsn(
    environment: cabc.Mapping[str, str],
    provider: str,
) -> SentryDsn | None:
    """Parse SENTRY_DSN once when Sentry is the selected provider."""
    if provider != "sentry":
        return None
    raw = environment.get(SENTRY_DSN_ENV, "").strip()
    if not raw:
        msg = f"{SENTRY_DSN_ENV} must be set when {ALERT_PROVIDER_ENV} is sentry."
        raise RecoverySettingsError(msg)
    try:
        return SentryDsn.parse(raw)
    except SentryConfigurationError as error:
        raise RecoverySettingsError(str(error)) from None


def load_alert_settings(
    environment: cabc.Mapping[str, str] | None = None,
) -> AlertSettings:
    """Load alerting settings without requiring database or pricing settings.

    Parameters
    ----------
    environment : collections.abc.Mapping[str, str] | None
        Environment mapping; defaults to ``os.environ``.

    Returns
    -------
    AlertSettings
        Validated alerting settings with a parsed DSN when required.

    Invalid alert settings raise :class:`RecoverySettingsError`.
    """
    env = os.environ if environment is None else environment
    provider = _validated_alert_provider(env.get(ALERT_PROVIDER_ENV))
    return AlertSettings(
        log_level=_validated_log_level(env.get(LOG_LEVEL_ENV)),
        alert_provider=provider,
        alert_environment=_validated_alert_environment(env.get(ALERT_ENVIRONMENT_ENV)),
        sentry_dsn=_validated_sentry_dsn(env, provider),
        recovery_schedule=_validated_schedule(env.get(RECOVERY_SCHEDULE_ENV)),
    )


def _pricing_directory(environment: cabc.Mapping[str, str]) -> pathlib.Path:
    """Resolve the existing pricing-catalogue directory from settings."""
    return resolve_pricing_directory(
        environment,
        error_type=RecoverySettingsError,
    )


def _database_url(environment: cabc.Mapping[str, str]) -> str:
    """Return a validated PostgreSQL connection URL."""
    database_url = environment.get(DATABASE_URL_ENV, "").strip()
    if not database_url:
        msg = f"{DATABASE_URL_ENV} must be set."
        raise RecoverySettingsError(msg)
    try:
        normalize_database_urls(database_url)
    except (ArgumentError, ValueError, RuntimeError) as error:
        if isinstance(error, (ArgumentError, ValueError)):
            msg = f"{DATABASE_URL_ENV} must be a valid PostgreSQL URL."
            raise RecoverySettingsError(msg) from None
        raise RecoverySettingsError(str(error)) from None
    return database_url


def load_recovery_settings(
    environment: cabc.Mapping[str, str] | None = None,
) -> RecoverySettings:
    """Load and validate recovery settings from the environment.

    Parameters
    ----------
    environment : collections.abc.Mapping[str, str] | None
        Environment mapping; defaults to ``os.environ``.

    Returns
    -------
    RecoverySettings
        Validated settings without provider or authorization secrets.

    Invalid or missing settings raise :class:`RecoverySettingsError`.
    """
    env = os.environ if environment is None else environment
    database_url = _database_url(env)
    owner_raw = env.get(OWNER_ENV)
    owner = owner_raw.strip() or None if owner_raw is not None else None
    alert = load_alert_settings(env)
    return RecoverySettings(
        database_url=database_url,
        log_level=alert.log_level,
        owner=owner,
        pricing_snapshot_directory=_pricing_directory(env),
        alert_provider=alert.alert_provider,
        alert_environment=alert.alert_environment,
        sentry_dsn=alert.sentry_dsn,
        recovery_schedule=alert.recovery_schedule,
    )


__all__ = [
    "ALERT_ENVIRONMENT_ENV",
    "ALERT_PROVIDER_ENV",
    "DATABASE_URL_ENV",
    "DEFAULT_ALERT_ENVIRONMENT",
    "DEFAULT_ALERT_PROVIDER",
    "DEFAULT_LOG_LEVEL",
    "DEFAULT_RECOVERY_SCHEDULE",
    "LOG_LEVEL_ENV",
    "OWNER_ENV",
    "RECOVERY_SCHEDULE_ENV",
    "SENTRY_DSN_ENV",
    "AlertSettings",
    "RecoverySettings",
    "RecoverySettingsError",
    "load_alert_settings",
    "load_recovery_settings",
]

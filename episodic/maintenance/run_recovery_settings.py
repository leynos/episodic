"""Environment settings for the recovery maintenance command."""

import dataclasses as dc
import os
import pathlib  # ruff: ignore[typing-only-standard-library-import] - dataclass annotation is evaluated at runtime.
import typing as typ

from sqlalchemy.exc import ArgumentError

from episodic.canonical.storage.database_url import normalize_database_urls
from episodic.generation.pricing_snapshot_settings import resolve_pricing_directory
from episodic.logging import LogLevel

if typ.TYPE_CHECKING:
    import collections.abc as cabc

DATABASE_URL_ENV = "DATABASE_URL"
LOG_LEVEL_ENV = "EPISODIC_LOG_LEVEL"
OWNER_ENV = "GENERATION_RUN_RECOVERY_OWNER"
DEFAULT_LOG_LEVEL = "INFO"


class RecoverySettingsError(RuntimeError):
    """Raised when maintenance settings are missing or invalid."""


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
    """

    database_url: str = dc.field(repr=False)
    log_level: str
    owner: str | None
    pricing_snapshot_directory: pathlib.Path


def _validated_log_level(raw: str | None) -> str:
    """Return a valid logging level, defaulting only when absent."""
    if raw is None or not raw.strip():
        return DEFAULT_LOG_LEVEL
    normalized = raw.strip().upper()
    if normalized not in LogLevel.__members__:
        msg = f"{LOG_LEVEL_ENV} must name a valid logging level."
        raise RecoverySettingsError(msg)
    return normalized


def _pricing_directory(environment: cabc.Mapping[str, str]) -> pathlib.Path:
    """Resolve the existing pricing-catalogue directory from settings."""
    return resolve_pricing_directory(
        environment,
        error_type=RecoverySettingsError,
    )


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

    Raises
    ------
    RecoverySettingsError
        If a required setting is missing or a value is invalid.
    """
    env = os.environ if environment is None else environment
    database_url = env.get(DATABASE_URL_ENV, "").strip()
    if not database_url:
        msg = f"{DATABASE_URL_ENV} must be set."
        raise RecoverySettingsError(msg)
    try:
        normalize_database_urls(database_url)
    except (ArgumentError, RuntimeError) as error:
        if isinstance(error, ArgumentError):
            msg = f"{DATABASE_URL_ENV} must be a valid PostgreSQL URL."
            raise RecoverySettingsError(msg) from None
        raise RecoverySettingsError(str(error)) from None
    owner_raw = env.get(OWNER_ENV)
    owner = owner_raw.strip() or None if owner_raw is not None else None
    return RecoverySettings(
        database_url=database_url,
        log_level=_validated_log_level(env.get(LOG_LEVEL_ENV)),
        owner=owner,
        pricing_snapshot_directory=_pricing_directory(env),
    )


__all__ = [
    "DATABASE_URL_ENV",
    "DEFAULT_LOG_LEVEL",
    "LOG_LEVEL_ENV",
    "OWNER_ENV",
    "RecoverySettings",
    "RecoverySettingsError",
    "load_recovery_settings",
]

"""Parse generation-run lease settings from the process environment."""

import math
import typing as typ

from episodic.generation.launcher_deadline import LeaseSettings

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_DEFAULT_GENERATION_RUN_LEASE_SECONDS = 900.0
_DEFAULT_GENERATION_RUN_LEASE_MARGIN_SECONDS = 60.0


def _optional_positive_float(
    environment: cabc.Mapping[str, str],
    name: str,
    default: float,
) -> float:
    """Return an optional positive finite number setting or its default."""
    raw = environment.get(name)
    if raw is None:
        return default
    stripped = raw.strip()
    if not stripped:
        return default
    try:
        value = float(stripped)
    except ValueError as exc:
        msg = f"{name} must be a positive number."
        raise ValueError(msg) from exc
    if not math.isfinite(value) or value <= 0:
        msg = f"{name} must be a positive number."
        raise ValueError(msg)
    return value


def lease_settings_from_environment(
    environment: cabc.Mapping[str, str],
) -> LeaseSettings:
    """Parse and validate the generation-run lease settings.

    Returns
    -------
    LeaseSettings
        Lease length and margin read from ``GENERATION_RUN_LEASE_SECONDS`` and
        ``GENERATION_RUN_LEASE_MARGIN_SECONDS``.

    Raises
    ------
    ValueError
        If a setting is not a positive number or the pair leaves no positive
        execution window.
    """
    try:
        return LeaseSettings(
            lease_seconds=_optional_positive_float(
                environment,
                "GENERATION_RUN_LEASE_SECONDS",
                _DEFAULT_GENERATION_RUN_LEASE_SECONDS,
            ),
            margin_seconds=_optional_positive_float(
                environment,
                "GENERATION_RUN_LEASE_MARGIN_SECONDS",
                _DEFAULT_GENERATION_RUN_LEASE_MARGIN_SECONDS,
            ),
        )
    except ValueError as exc:
        msg = (
            "GENERATION_RUN_LEASE_SECONDS and GENERATION_RUN_LEASE_MARGIN_SECONDS "
            f"must define a positive execution window: {exc}"
        )
        raise ValueError(msg) from exc

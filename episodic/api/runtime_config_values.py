"""Shared validation values for HTTP runtime configuration settings.

``_load_runtime_config`` and ``_load_pricing_settings`` use these helpers so
invalid deployment settings fail before application construction with one
``RuntimeConfigurationError`` contract.
"""

import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class RuntimeConfigurationError(RuntimeError):
    """Raised when HTTP-runtime configuration cannot be validated.

    Examples
    --------
    Missing required settings cause ``_load_runtime_config`` to raise this
    error before application construction.
    """


def _optional_positive_int(
    environment: cabc.Mapping[str, str],
    name: str,
    default: int,
) -> int:
    """Return an optional positive integer setting or its configured default."""
    raw = environment.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        msg = f"{name} must be a positive integer."
        raise RuntimeConfigurationError(msg) from exc
    if value < 1:
        msg = f"{name} must be a positive integer."
        raise RuntimeConfigurationError(msg)
    return value

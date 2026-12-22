"""Resolve the configured pricing-snapshot directory from settings.

The API runtime configuration and the recovery maintenance command both read
``PRICING_SNAPSHOT_DIRECTORY`` and reject a missing directory. This module holds
the shared path-resolution rule while each composition root supplies its own
configuration error type.
"""

import pathlib
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

PRICING_DIRECTORY_SETTING = "PRICING_SNAPSHOT_DIRECTORY"
DEFAULT_PRICING_DIRECTORY = pathlib.Path("config/pricing-snapshots")
_REPOSITORY_ROOT = pathlib.Path(__file__).resolve().parents[2]


def resolve_pricing_directory(
    environment: cabc.Mapping[str, str],
    *,
    error_type: type[Exception],
) -> pathlib.Path:
    """Resolve the existing pricing-catalogue directory from settings.

    Parameters
    ----------
    environment : collections.abc.Mapping[str, str]
        Environment mapping holding ``PRICING_SNAPSHOT_DIRECTORY``.
    error_type : type[Exception]
        Configuration error raised when the resolved path is not a directory.

    Returns
    -------
    pathlib.Path
        Absolute, resolved path to the pricing snapshot directory.

    Raises
    ------
    Exception
        An instance of ``error_type`` when the resolved path is not an
        existing directory.
    """  # ruff: ignore[docstring-extraneous-exception]  # Caller supplies the configuration error class.
    configured = environment.get(PRICING_DIRECTORY_SETTING, "").strip()
    candidate = pathlib.Path(configured) if configured else DEFAULT_PRICING_DIRECTORY
    directory = candidate if candidate.is_absolute() else _REPOSITORY_ROOT / candidate
    resolved = directory.resolve()
    if not resolved.is_dir():
        msg = f"{PRICING_DIRECTORY_SETTING} must name an existing directory."
        raise error_type(msg)
    return resolved


__all__ = [
    "DEFAULT_PRICING_DIRECTORY",
    "PRICING_DIRECTORY_SETTING",
    "resolve_pricing_directory",
]

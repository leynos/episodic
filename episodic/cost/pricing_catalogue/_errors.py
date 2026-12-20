"""Errors raised while loading a file-backed pricing catalogue or bindings.

The file loader, strict document reader, and evaluator bindings loader raise
``PricingCatalogueError`` naming the offending file so start-up failures point
operators at the broken input.
"""

import typing as typ

if typ.TYPE_CHECKING:
    import pathlib


class PricingCatalogueError(ValueError):
    """Raised when a pricing card cannot be loaded or is ambiguous.

    The message always names the offending file so an operator can find it.
    """


def fail_catalogue_file(
    path: pathlib.Path,
    message: str,
    *,
    label: str,
) -> typ.NoReturn:
    """Raise a catalogue error naming the offending file and its label."""
    msg = f"{label} {path}: {message}"
    raise PricingCatalogueError(msg)

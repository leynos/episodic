"""Violating inbound adapter that star-imports a re-exported outbound adapter."""

from . import *  # ruff: ignore[star-import]  # Fixture requires star-imported re-exports.

ADAPTER = StorageAdapter()  # ruff: ignore[possibly-undefined-name-with-star-import]  # The fixture deliberately exercises architecture analysis of star re-exports.

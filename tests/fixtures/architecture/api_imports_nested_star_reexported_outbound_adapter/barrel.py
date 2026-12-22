"""Star-only barrel that forwards public storage exports."""

from .storage import *  # ruff: ignore[star-import]  # The fixture deliberately exercises architecture analysis of star re-exports.

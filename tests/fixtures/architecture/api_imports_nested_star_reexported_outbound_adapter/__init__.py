"""Fixture package that star-re-exports an outbound adapter."""

from .barrel import *  # ruff: ignore[star-import]  # The fixture deliberately exercises architecture analysis of star re-exports.

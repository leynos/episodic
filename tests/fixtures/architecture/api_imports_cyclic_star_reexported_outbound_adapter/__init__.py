"""Fixture package that star-re-exports through a cyclic barrel."""

from .b import *  # ruff: ignore[star-import]  # The fixture deliberately exercises architecture analysis of star re-exports.

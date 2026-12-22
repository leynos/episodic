"""Cyclic star barrel that forwards exports from module a."""

from .a import *  # ruff: ignore[star-import]  # The fixture deliberately exercises architecture analysis of star re-exports.

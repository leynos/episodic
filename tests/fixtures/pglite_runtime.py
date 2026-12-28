"""Prime Phlump's verified Node runtime for Episodic database tests.

The worker and short-lived process fixtures each own private listeners. Their
only shared resource is the immutable, receipt-checked dependency cache.
"""

import os
import pathlib
import typing as typ

import pytest

if typ.TYPE_CHECKING:
    from pathlib import Path

try:
    from py_pglite import provision_dependencies

    PGLITE_AVAILABLE = True
except ImportError:  # pragma: no cover - optional development dependency
    PGLITE_AVAILABLE = False


PGLITE_START_ATTEMPTS = 3


def should_use_pglite() -> bool:
    """Return whether tests should use Phlump, failing on invalid setup."""
    allowed_values = {"sqlite", "pglite"}
    target = os.getenv("EPISODIC_TEST_DB", "pglite").lower()
    if target not in allowed_values:
        msg = (
            f"Unsupported EPISODIC_TEST_DB value: {target!r}. "
            f"Allowed values are: {', '.join(sorted(allowed_values))}."
        )
        raise RuntimeError(msg)
    if target == "sqlite":
        return False
    if not PGLITE_AVAILABLE:
        msg = (
            "Database-backed tests requested via EPISODIC_TEST_DB="
            f"{target!r}, but the pinned Phlump test dependency is unavailable. "
            "Install the development dependencies (see docs/testing-"
            "sqlalchemy-with-pytest-and-py-pglite.md) or set "
            "EPISODIC_TEST_DB=sqlite."
        )
        raise RuntimeError(msg)
    return True


@pytest.fixture(scope="session")
def pglite_dependency_cache() -> Path:
    """Keep the verified build cache in this worktree across xdist workers."""
    worktree = pathlib.Path(__file__).resolve().parents[2]
    return worktree / ".uv-cache" / "phlump-runtime"


@pytest.fixture(scope="session")
def pglite_node_modules(pglite_dependency_cache: Path) -> Path:
    """Prime the pinned runtime once before any private server starts."""
    if not should_use_pglite():
        pytest.skip("EPISODIC_TEST_DB=sqlite disables PGlite-backed fixtures.")
    return provision_dependencies(pglite_dependency_cache).node_modules


__all__ = [
    "PGLITE_AVAILABLE",
    "PGLITE_START_ATTEMPTS",
    "pglite_dependency_cache",
    "pglite_node_modules",
    "should_use_pglite",
]

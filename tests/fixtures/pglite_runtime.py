"""Prime Phlump's verified Node runtime for Episodic database tests.

The worker and short-lived process fixtures each own private listeners. Their
only shared resource is the immutable, receipt-checked dependency cache.
"""

import os
import pathlib
import typing as typ

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

if typ.TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.engine import URL
    from sqlalchemy.ext.asyncio import AsyncEngine

try:
    from py_pglite import provision_dependencies

    PGLITE_AVAILABLE = True
except ImportError:  # pragma: no cover - optional development dependency
    PGLITE_AVAILABLE = False


PGLITE_START_ATTEMPTS = 3


def should_use_pglite() -> bool:
    """Select the database test backend.

    Returns
    -------
    bool
        False only for explicit SQLite selection.

    Raises
    ------
    RuntimeError
        If the selector is invalid or the requested Phlump package is absent.
    """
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
    """Locate the runtime cache shared by xdist workers.

    Returns
    -------
    Path
        Absolute path to ``.uv-cache/phlump-runtime`` in this worktree.
    """
    worktree = pathlib.Path(__file__).resolve().parents[2]
    return worktree / ".uv-cache" / "phlump-runtime"


@pytest.fixture(scope="session")
def pglite_node_environment(
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    """Provide a writable session root separate from the dependency cache.

    Parameters
    ----------
    tmp_path_factory : pytest.TempPathFactory
        Factory for the current pytest worker's temporary directories.

    Returns
    -------
    Path
        Private work directory for consumers of the legacy fixture name.
    """
    if not should_use_pglite():
        pytest.skip("EPISODIC_TEST_DB=sqlite disables PGlite-backed fixtures.")
    return tmp_path_factory.mktemp("pglite-node-env")


def create_pglite_runtime_engine(
    database_url: str | URL, **kwargs: object
) -> AsyncEngine:
    """Disable named prepares for engines sharing PGlite's backend.

    Parameters
    ----------
    database_url : str or URL
        SQLAlchemy connection URL for the private listener.
    **kwargs : object
        Engine options. The copied driver arguments always receive
        ``prepare_threshold=None`` to avoid collisions across clients.

    Returns
    -------
    AsyncEngine
        Test runtime engine owned and disposed by the application.
    """
    connect_args = kwargs.pop("connect_args", None)
    driver_options = (
        {}
        if connect_args is None
        else dict(typ.cast("dict[str, object]", connect_args))
    )
    driver_options["prepare_threshold"] = None
    return create_async_engine(database_url, connect_args=driver_options, **kwargs)


@pytest.fixture(scope="session")
def pglite_node_modules(pglite_dependency_cache: Path) -> Path:
    """Prime the pinned runtime once before any private server starts.

    Parameters
    ----------
    pglite_dependency_cache : Path
        Worktree location for verified runtime installations.

    Returns
    -------
    Path
        Verified Node modules used by offline listeners.

    Notes
    -----
    Phlump propagates ``ProvisioningError`` when installation or verification
    fails. An invalid selector or missing dependency raises ``RuntimeError``
    before provisioning begins.
    """
    if not should_use_pglite():
        pytest.skip("EPISODIC_TEST_DB=sqlite disables PGlite-backed fixtures.")
    return provision_dependencies(pglite_dependency_cache).node_modules


__all__ = [
    "PGLITE_AVAILABLE",
    "PGLITE_START_ATTEMPTS",
    "pglite_dependency_cache",
    "pglite_node_environment",
    "pglite_node_modules",
    "should_use_pglite",
]

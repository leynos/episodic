"""Granian factory for process tests using the shared PGlite backend."""

import typing as typ
from unittest import mock

from episodic.api import runtime
from tests.fixtures.pglite_runtime import create_pglite_runtime_engine

if typ.TYPE_CHECKING:
    from falcon import asgi


def create_app_from_env() -> asgi.App:
    """Prepare only the test process's database engine before app creation."""
    with mock.patch.object(
        runtime, "create_async_engine", create_pglite_runtime_engine
    ):
        return runtime.create_app_from_env()

"""Granian factory for process tests using the shared PGlite backend.

Patch ``episodic.api.runtime.create_async_engine`` only while the Granian
child constructs its test application.
"""

import typing as typ
from unittest import mock

from episodic.api import runtime
from tests.fixtures.pglite_runtime import create_pglite_runtime_engine

if typ.TYPE_CHECKING:
    from falcon import asgi


def create_app_from_env() -> asgi.App:
    """Build the Granian test application from its environment.

    Returns
    -------
    falcon.asgi.App
        Episodic's ASGI application with named prepares disabled for PGlite.
    """
    # Child processes cannot inherit the parent fixture's Python patch.
    # Restore the production binding as soon as the app has its engine.
    with mock.patch.object(
        runtime, "create_async_engine", create_pglite_runtime_engine
    ):
        return runtime.create_app_from_env()

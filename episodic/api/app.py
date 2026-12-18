"""Falcon ASGI entry point for canonical HTTP APIs.

This module exposes :func:`create_app`, which wires the canonical series
profile, episode template, reference-document, and health resources into a
Falcon ASGI application. Callers pass a typed dependency object and receive a
ready-to-serve app object.

Example
-------
from episodic.api import ApiDependencies, create_app
from episodic.generation.episode_run_commands import RunOfferRegistry

dependencies = ApiDependencies(
    uow_factory=uow_factory,
    offers=RunOfferRegistry(),
)
app = create_app(dependencies)  # Returns a Falcon ASGI app with API routes.
"""

import typing as typ
from functools import partial

from falcon import asgi

from episodic.logging import get_logger, log_error
from episodic.request_correlation import build_correlation_middleware

from .authorization import AuthorizationMiddleware
from .authorization_observability import (
    AuthorizationObservabilityPort,
    AuthorizationObserver,
)
from .errors import serialize_http_error
from .generation_metrics import _GenerationRouteMetricsMiddleware
from .routes import _register_api_routes

if typ.TYPE_CHECKING:
    from .dependencies import ApiDependencies, ShutdownHook, StartupHook


logger = get_logger(__name__)


class _ShutdownHooksMiddleware:
    """Run injected async cleanup hooks during the ASGI shutdown phase."""

    def __init__(self, shutdown_hooks: tuple[ShutdownHook, ...]) -> None:
        """Store the shutdown hooks to run in order."""
        self._shutdown_hooks = shutdown_hooks

    async def process_shutdown(
        self,
        scope: dict[str, typ.Any],
        event: dict[str, typ.Any],
    ) -> None:
        """Release runtime-managed resources before the process exits."""
        del scope, event
        first_failure: Exception | None = None
        for shutdown_hook in self._shutdown_hooks:
            try:
                await shutdown_hook()
            except Exception as exc:  # ruff: ignore[catch-exception-or-base-exception] - cleanup must attempt every hook.
                log_error(logger, "ASGI shutdown hook failed.", exc_info=True)
                if first_failure is None:
                    first_failure = exc
        if first_failure is not None:
            raise first_failure


class _StartupHooksMiddleware:
    """Run injected async startup hooks during the ASGI startup phase."""

    def __init__(self, startup_hooks: tuple[StartupHook, ...]) -> None:
        """Store the startup hooks to run in order."""
        self._startup_hooks = startup_hooks

    async def process_startup(
        self,
        scope: dict[str, typ.Any],
        event: dict[str, typ.Any],
    ) -> None:
        """Run every startup hook in order, letting a failure abort startup."""
        del scope, event
        for startup_hook in self._startup_hooks:
            try:
                await startup_hook()
            except Exception:
                log_error(logger, "ASGI startup hook failed.", exc_info=True)
                raise


def create_app(
    dependencies: ApiDependencies,
    *,
    authorization_observer: AuthorizationObservabilityPort | None = None,
) -> asgi.App:
    """Build a Falcon application and its API-boundary middleware.

    Parameters
    ----------
    dependencies : ApiDependencies
        Ports and adapters used by the canonical API resources.
    authorization_observer : AuthorizationObservabilityPort | None, optional
        Observer for authorization logs and bounded failure metrics. When
        omitted, the composition root builds one from the application logging
        and metrics ports.

    Returns
    -------
    asgi.App
        The configured Falcon ASGI application.
    """
    app = asgi.App()
    if authorization_observer is None:
        authorization_observer = AuthorizationObserver(
            get_logger("episodic.api.authorization"),
            dependencies.metrics,
        )
    # Authorization logs its outcomes, so the identifier must exist first.
    app.add_middleware(
        build_correlation_middleware(
            dependencies.correlation,
            metrics=dependencies.metrics,
            logger=get_logger("episodic.api.request_correlation"),
        )
    )
    app.add_middleware(
        AuthorizationMiddleware(dependencies.authorization, authorization_observer)
    )
    app.add_middleware(
        _GenerationRouteMetricsMiddleware(
            dependencies.metrics,
            dependencies.monotonic_clock,
        )
    )
    if dependencies.startup_hooks:
        # Falcon supports lifespan middleware at runtime, but its exported
        # middleware type union does not model process_startup-only hooks.
        app.add_middleware(
            typ.cast("typ.Any", _StartupHooksMiddleware(dependencies.startup_hooks))
        )
    if dependencies.shutdown_hooks:
        # Falcon supports lifespan middleware at runtime, but its exported
        # middleware type union does not model process_shutdown-only hooks.
        app.add_middleware(
            typ.cast("typ.Any", _ShutdownHooksMiddleware(dependencies.shutdown_hooks))
        )
    emit_error = dependencies.unmapped_error_emitter
    if emit_error is None:
        emit_error = partial(log_error, logger)
    app.set_error_serializer(partial(serialize_http_error, emit_error=emit_error))

    _register_api_routes(app, dependencies)

    return app

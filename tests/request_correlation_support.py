"""Shared helpers for request-correlation HTTP tests."""

import contextlib
import dataclasses as dc
import typing as typ

import httpx

from episodic.api import ApiDependencies, create_app
from episodic.api.authorization import (
    AuthorizationDecision,
    AuthorizationPort,
    PermitAll,
)
from episodic.generation.episode_run_commands import RunOfferRegistry
from episodic.observability import NoopMetrics
from episodic.request_correlation import CorrelationSettings
from tests import test_http_service_scaffold_support as scaffold_support

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from falcon import asgi
    from httpx._transports.asgi import _ASGIApp

    from episodic.api.authorization import AuthorizationContext
    from episodic.observability import MetricsPort

UNTRUSTED_REMOTE_ADDRESS = ("203.0.113.9", 5000)
TRUSTED_REMOTE_ADDRESS = ("10.0.0.5", 5000)


@dc.dataclass(slots=True)
class RecordingMetrics:
    """Capture bounded counter increments and latency observations."""

    counters: list[tuple[str, dict[str, str]]] = dc.field(default_factory=list)
    latencies: list[tuple[str, float, dict[str, str]]] = dc.field(default_factory=list)

    def increment_counter(
        self,
        name: str,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Record one bounded counter increment."""
        self.counters.append((name, dict(labels)))

    def observe_latency_ms(
        self,
        name: str,
        value: float,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Record one bounded latency observation."""
        self.latencies.append((name, value, dict(labels)))


class RaisingMetrics(NoopMetrics):
    """Metrics sink that raises from every operation."""

    @typ.override
    def increment_counter(
        self,
        name: str,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Raise from a counter increment."""
        del name, labels
        msg = "metrics sink unavailable"
        raise RuntimeError(msg)

    @typ.override
    def observe_latency_ms(
        self,
        name: str,
        value: float,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Raise from a latency observation."""
        del name, value, labels
        msg = "metrics sink unavailable"
        raise RuntimeError(msg)


class ContextProbeMiddleware:
    """Record each request's selected correlation identifier after it is set."""

    def __init__(self, observed: list[str | None]) -> None:
        """Store the list that receives selected identifiers."""
        self._observed = observed

    async def process_request(
        self,
        req: asgi.Request,
        resp: asgi.Response,
    ) -> None:
        """Capture ``req.context.correlation_id`` for the current request."""
        del resp
        self._observed.append(getattr(req.context, "correlation_id", None))


class RecordingAuthorization:
    """Authorization adapter that records the active correlation identifier."""

    def __init__(self) -> None:
        """Initialize the observed-identifier list."""
        self.observed: list[str | None] = []

    async def decide(self, context: AuthorizationContext) -> AuthorizationDecision:
        """Record the active identifier and permit the request."""
        del context
        from episodic.request_correlation import current_request_correlation_id

        self.observed.append(current_request_correlation_id())
        return AuthorizationDecision.PERMIT


def build_correlation_dependencies(
    *,
    settings: CorrelationSettings | None = None,
    metrics: MetricsPort | None = None,
    authorization: AuthorizationPort | None = None,
) -> ApiDependencies:
    """Build API dependencies wired with correlation settings and test ports."""
    return ApiDependencies(
        offers=RunOfferRegistry(),
        uow_factory=scaffold_support.unexpected_uow_factory,
        authorization=PermitAll() if authorization is None else authorization,
        metrics=NoopMetrics() if metrics is None else metrics,
        correlation=CorrelationSettings() if settings is None else settings,
    )


@contextlib.asynccontextmanager
async def correlation_client(
    dependencies: ApiDependencies,
    *,
    remote_address: tuple[str, int] = UNTRUSTED_REMOTE_ADDRESS,
    observed: list[str | None] | None = None,
) -> cabc.AsyncGenerator[httpx.AsyncClient]:
    """Yield an ASGI client with a controlled peer address and context probe."""
    app = create_app(dependencies)
    if observed is not None:
        app.add_middleware(typ.cast("typ.Any", ContextProbeMiddleware(observed)))
    transport = httpx.ASGITransport(
        app=typ.cast("_ASGIApp", app),
        client=remote_address,
    )
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        yield client

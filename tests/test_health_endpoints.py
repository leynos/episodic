"""Tests for HTTP health endpoint behaviour."""

import asyncio
import typing as typ

import httpx
import pytest
from falcon import asgi

import tests.test_http_service_scaffold_support as scaffold_support
from episodic.generation.episode_run_commands import RunOfferRegistry

if typ.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion

if typ.TYPE_CHECKING:
    from httpx._transports.asgi import _ASGIApp


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("endpoint", "expected_body"),
    [
        pytest.param(
            "/health/live",
            {"status": "ok", "checks": [{"name": "application", "status": "ok"}]},
            id="liveness",
        ),
        pytest.param(
            "/health/ready",
            {"status": "ok", "checks": []},
            id="readiness_no_probes",
        ),
    ],
)
async def test_health_endpoints_without_probes_return_ok(
    endpoint: str,
    expected_body: dict[str, object],
) -> None:
    """Expose the baseline health contract when no probes are configured."""
    from episodic.api import ApiDependencies, create_app

    app = create_app(
        ApiDependencies(
            offers=RunOfferRegistry(),
            uow_factory=scaffold_support.unexpected_uow_factory,
        )
    )
    transport = httpx.ASGITransport(app=typ.cast("_ASGIApp", app))
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        response = await client.get(endpoint)

    assert response.status_code == 200, "health response status must be HTTP 200"
    assert response.json() == expected_body, (
        "health response body must match the expected probe payload"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("probe_result", "expected_status", "expected_body"),
    [
        pytest.param(
            True,
            200,
            {"status": "ok", "checks": [{"name": "database", "status": "ok"}]},
            id="probe_success",
        ),
        pytest.param(
            False,
            503,
            {"status": "error", "checks": [{"name": "database", "status": "error"}]},
            id="probe_failure",
        ),
    ],
)
async def test_health_ready_route_reflects_probe_result(
    probe_result: bool,  # ruff: ignore[boolean-annotated-positional-parameter]  # pytest.mark.parametrize injects a bool fixture value directly
    expected_status: int,
    expected_body: dict[str, object],
) -> None:
    """Report probe results without mutating the domain."""
    from episodic.api import ApiDependencies, ReadinessProbe, create_app

    async def check_database() -> bool:
        """Yield once, then report the parametrized probe result.

        Returns
        -------
        bool
            The ``probe_result`` value for this test case.
        """
        await asyncio.sleep(0)
        return probe_result

    app = create_app(
        ApiDependencies(
            offers=RunOfferRegistry(),
            uow_factory=scaffold_support.unexpected_uow_factory,
            readiness_probes=(ReadinessProbe(name="database", check=check_database),),
        )
    )
    transport = httpx.ASGITransport(app=typ.cast("_ASGIApp", app))
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        response = await client.get("/health/ready")

    assert response.status_code == expected_status, (
        "readiness response status must match the probe result"
    )
    assert response.json() == expected_body, (
        "readiness response body must match the expected probe payload"
    )


@pytest.mark.asyncio
async def test_health_ready_route_treats_probe_exceptions_as_failures() -> None:
    """Map unexpected probe exceptions to the documented not-ready response."""
    from episodic.api import ApiDependencies, ReadinessProbe, create_app

    async def check_database() -> bool:
        """Yield once, then fail the probe with a RuntimeError.

        Raises
        ------
        RuntimeError
            Always, to simulate an unexpected probe failure.
        """
        await asyncio.sleep(0)
        msg = "probe failed"
        raise RuntimeError(msg)

    app = create_app(
        ApiDependencies(
            offers=RunOfferRegistry(),
            uow_factory=scaffold_support.unexpected_uow_factory,
            readiness_probes=(ReadinessProbe(name="database", check=check_database),),
        )
    )
    transport = httpx.ASGITransport(app=typ.cast("_ASGIApp", app))
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        response = await client.get("/health/ready")

    assert response.status_code == 503, "probe exception must return HTTP 503"
    assert response.json() == {
        "status": "error",
        "checks": [{"name": "database", "status": "error"}],
    }, "probe exception must return the documented readiness error payload"


@pytest.mark.asyncio
async def test_health_ready_route_uses_domain_health_observer(
    snapshot: SnapshotAssertion,
) -> None:
    """Adapt a domain observer to the established Falcon readiness contract."""
    from episodic.api.resources.health import HealthReadyResource
    from episodic.canonical.health import HealthCheck, HealthReport, HealthStatus

    class StubHealthObserver:
        """Observe a fixed report with database OK and queue in error."""

        async def observe(self) -> HealthReport:
            """Return the fixed database-OK, queue-error health report.

            Returns
            -------
            HealthReport
                Report with one OK check and one error check.
            """
            await asyncio.sleep(0)
            return HealthReport.from_checks((
                HealthCheck("database", HealthStatus.OK),
                HealthCheck("queue", HealthStatus.ERROR),
            ))

    resource = HealthReadyResource(StubHealthObserver())
    app = asgi.App()
    app.add_route("/health/ready", resource)
    transport = httpx.ASGITransport(app=typ.cast("_ASGIApp", app))
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        response = await client.get("/health/ready")

    assert response.status_code == 503, (
        "domain observer error report must return HTTP 503"
    )
    assert response.json() == snapshot, (
        "domain-observer readiness response must match its snapshot"
    )

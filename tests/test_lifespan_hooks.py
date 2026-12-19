"""Tests for HTTP app lifespan hook behaviour."""

import asyncio
import typing as typ

import pytest

import tests.test_http_service_scaffold_support as scaffold_support
from episodic.generation.episode_run_commands import RunOfferRegistry

if typ.TYPE_CHECKING:
    from pathlib import Path

    import httpx
    from falcon import asgi
    from httpx._transports.asgi import _ASGIApp


class _ShutdownTimeline:
    """Record runtime shutdown steps in execution order."""

    def __init__(self) -> None:
        """Start with no recorded shutdown events."""
        self.events: list[str] = []

    async def shutdown_database(self) -> None:
        """Record the database disposal during shutdown."""
        await asyncio.sleep(0)
        self.events.append("database.dispose")

    async def check_database(self) -> bool:
        """Report the database as ready after one event-loop tick."""
        await asyncio.sleep(0)
        return True

    async def shutdown_launcher(self) -> None:
        """Record the generation launcher shutdown."""
        await asyncio.sleep(0)
        self.events.append("launcher.shutdown")

    async def shutdown_pricing(self) -> None:
        """Record the pricing refresher shutdown before generation stops."""
        await asyncio.sleep(0)
        self.events.append("pricing_refresher.shutdown")

    async def close_llm(self) -> None:
        """Record the LLM port close during shutdown."""
        await asyncio.sleep(0)
        self.events.append("llm_port.aclose")

    def unit_of_work_factory(self) -> object:
        """Return a placeholder unit-of-work object."""
        return object()


def _app_with_shutdown_timeline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    timeline: _ShutdownTimeline,
) -> asgi.App:
    """Create the app with runtime hooks wired to the recorded timeline."""
    from unittest import mock

    from episodic.api import runtime as runtime_module

    monkeypatch.setenv("DATABASE_URL", "postgresql://example.test/episodic")
    monkeypatch.setenv("SOURCE_INTAKE_OBJECT_STORE_ROOT", str(tmp_path))
    monkeypatch.setenv("API_AUTHORIZATION_BEARER_TOKEN", "test-token")
    monkeypatch.setenv("API_AUTHORIZATION_PRINCIPAL_ID", "test-principal")
    probe = runtime_module.ReadinessProbe(
        name="database",
        check=timeline.check_database,
    )
    launcher = mock.Mock()
    launcher.shutdown.side_effect = timeline.shutdown_launcher
    llm_port = mock.Mock()
    llm_port.aclose.side_effect = timeline.close_llm
    pricing_runtime = mock.Mock()
    pricing_runtime.catalogue = mock.Mock()
    pricing_runtime.startup_hooks = ()
    pricing_runtime.shutdown_hooks = (timeline.shutdown_pricing,)
    with (
        mock.patch.object(
            runtime_module,
            "_build_database_probe",
            return_value=(
                probe,
                timeline.unit_of_work_factory,
                object,
                timeline.shutdown_database,
            ),
        ),
        mock.patch.object(runtime_module, "_build_llm_port", return_value=llm_port),
        mock.patch.object(
            runtime_module,
            "_build_pricing_runtime",
            return_value=pricing_runtime,
        ),
        mock.patch.object(
            runtime_module,
            "_build_generation_launcher",
            return_value=launcher,
        ),
    ):
        return runtime_module.create_app_from_env()


async def _run_lifespan_with_ordered_hooks(
    hook_field: typ.Literal["startup_hooks", "shutdown_hooks"],
) -> tuple[list[str], list[scaffold_support.LifespanEvent]]:
    """Run one startup or shutdown hook pair and return calls and events."""
    from episodic.api import ApiDependencies, create_app

    calls: list[str] = []
    first_completed = False

    async def first_hook() -> None:
        """Record the first hook and mark it completed."""
        nonlocal first_completed
        await asyncio.sleep(0)
        calls.append("first")
        first_completed = True

    async def second_hook() -> None:
        """Record the second hook after checking the first finished."""
        await asyncio.sleep(0)
        assert first_completed, "hooks must not run concurrently"
        calls.append("second")

    if hook_field == "startup_hooks":
        dependencies = ApiDependencies(
            offers=RunOfferRegistry(),
            uow_factory=scaffold_support.unexpected_uow_factory,
            startup_hooks=(first_hook, second_hook),
        )
    else:
        dependencies = ApiDependencies(
            offers=RunOfferRegistry(),
            uow_factory=scaffold_support.unexpected_uow_factory,
            shutdown_hooks=(first_hook, second_hook),
        )
    sent_events = await scaffold_support.run_asgi_lifespan(
        typ.cast("_ASGIApp", create_app(dependencies)),
        (
            {"type": "lifespan.startup"},
            {"type": "lifespan.shutdown"},
        ),
    )
    return calls, sent_events


@pytest.mark.asyncio
async def test_create_app_runs_shutdown_hooks_during_asgi_shutdown() -> None:
    """Run lifecycle cleanup hooks sequentially in their supplied order."""
    hook_calls, sent_events = await _run_lifespan_with_ordered_hooks("shutdown_hooks")

    assert hook_calls == ["first", "second"], (
        "shutdown hooks must run in supplied order"
    )
    assert sent_events == [
        {"type": "lifespan.startup.complete"},
        {"type": "lifespan.shutdown.complete"},
    ], "sent_events must contain completed startup and shutdown events"


@pytest.mark.asyncio
async def test_shutdown_runs_remaining_hooks_after_failure() -> None:
    """Attempt all ordered shutdown hooks before surfacing the first failure."""
    from episodic.api.app import _ShutdownHooksMiddleware

    calls: list[str] = []

    async def failing_hook() -> None:
        """Record the call, then raise the first hook's failure.

        Raises
        ------
        RuntimeError
            Always, with the message "first hook failed".
        """
        await asyncio.sleep(0)
        calls.append("failing")
        msg = "first hook failed"
        raise RuntimeError(msg)

    async def later_hook() -> None:
        """Record that the later shutdown hook ran."""
        await asyncio.sleep(0)
        calls.append("later")

    middleware = _ShutdownHooksMiddleware((failing_hook, later_hook))

    with pytest.raises(RuntimeError, match="first hook failed"):
        await middleware.process_shutdown({}, {})

    assert calls == ["failing", "later"], calls


@pytest.mark.asyncio
async def test_runtime_lifespan_shuts_down_generation_before_database(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Ensure runtime teardown cancels generation before disposing its database."""
    timeline = _ShutdownTimeline()
    app = _app_with_shutdown_timeline(monkeypatch, tmp_path, timeline)

    sent_events = await scaffold_support.run_asgi_lifespan(
        typ.cast("_ASGIApp", app),
        (
            scaffold_support.LifespanEvent(type="lifespan.startup"),
            scaffold_support.LifespanEvent(type="lifespan.shutdown"),
        ),
    )

    assert timeline.events == [
        "pricing_refresher.shutdown",
        "launcher.shutdown",
        "llm_port.aclose",
        "database.dispose",
    ], f"unexpected runtime shutdown order: {timeline.events!r}"
    assert sent_events == [
        {"type": "lifespan.startup.complete"},
        {"type": "lifespan.shutdown.complete"},
    ], f"unexpected lifespan events: {sent_events!r}"


@pytest.mark.asyncio
async def test_create_app_runs_startup_hooks_in_order() -> None:
    """Run startup hooks sequentially during ASGI startup."""
    calls, sent_events = await _run_lifespan_with_ordered_hooks("startup_hooks")

    assert calls == ["first", "second"], calls
    assert sent_events == [
        {"type": "lifespan.startup.complete"},
        {"type": "lifespan.shutdown.complete"},
    ], "run_asgi_lifespan must send both completion events"


@pytest.mark.asyncio
async def test_startup_hook_failure_fails_lifespan_startup() -> None:
    """A failing startup hook aborts the ASGI lifespan startup."""
    from episodic.api import ApiDependencies, create_app

    async def failing_startup() -> None:
        """Raise a startup failure."""
        await asyncio.sleep(0)
        msg = "startup hook failed"
        raise RuntimeError(msg)

    app = create_app(
        ApiDependencies(
            offers=RunOfferRegistry(),
            uow_factory=scaffold_support.unexpected_uow_factory,
            startup_hooks=(failing_startup,),
        )
    )

    with pytest.raises(RuntimeError, match="startup hook failed"):
        await scaffold_support.run_asgi_lifespan(
            typ.cast("_ASGIApp", app),
            ({"type": "lifespan.startup"},),
        )


@pytest.mark.asyncio
async def test_create_app_keeps_existing_canonical_routes_working(
    canonical_api_async_client: httpx.AsyncClient,
) -> None:
    """Keep the canonical-content routes available through the new seam."""
    response = await canonical_api_async_client.get("/v1/series-profiles")

    assert response.status_code == 200, "response status must be HTTP 200"
    assert response.json() == {"items": [], "limit": 20, "offset": 0, "total": 0}, (
        "response payload must match the empty series-profile page"
    )

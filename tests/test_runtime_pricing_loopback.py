"""Loopback end-to-end pricing discovery and runtime lifecycle tests."""

import contextlib
import http.server
import pathlib
import threading
import typing as typ

import pytest
import sqlalchemy as sa

from episodic.api.pricing_runtime import _build_pricing_runtime
from episodic.api.runtime_config import RuntimeConfig
from episodic.cost.pricing_catalogue.http_fetcher import HttpPricingDocumentFetcher
from episodic.cost.pricing_discovery_ports import PricingDiscoveryRefusedError
from episodic.cost.pricing_snapshot import PricedService, PricingSubject
from episodic.cost.storage.models import PricingSnapshotRecord
from episodic.cost.storage.pricing_revision_ledger import (
    SqlAlchemyPricingRevisionLedger,
)
from episodic.generation import GenerationSourceLimits
from episodic.observability import NoopTracer
from tests.cost_pricing_refresher_support import force_refresher_due
from tests.generation_run_launcher_observation_support import RecordingMetrics

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    type SessionFactory = async_sessionmaker[AsyncSession]

_FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "sla4oai"
_SUBJECT = PricingSubject(
    service_kind=PricedService.HELPER_SERVICE,
    provider_name="pedante-service",
    model="default",
    operation="evaluate",
)
_OPENAPI = (
    '{"openapi": "3.0.3", "info": {"title": "Pedante", "version": "1.0.0", '
    '"x-sla": "../sla/metered-plans.yaml"}, '
    '"paths": {"/evaluations": {"post": {"responses": '
    '{"200": {"description": "Accepted"}}}}}}'
)


class _DocumentServer(http.server.ThreadingHTTPServer):
    """Threaded loopback server holding mutable document routes."""

    routes: dict[str, tuple[int, str, bytes]]
    requests: list[str]


class _Handler(http.server.BaseHTTPRequestHandler):
    """Serve configured routes and record every requested path."""

    def do_GET(self) -> None:  # BaseHTTPRequestHandler supplies this name.
        """Record the path and answer with the configured route."""
        server = typ.cast("_DocumentServer", self.server)
        server.requests.append(self.path)
        status, content_type, body = server.routes.get(
            self.path,
            (404, "text/plain", b"missing"),
        )
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except BrokenPipeError, ConnectionResetError:
            pass

    def log_message(  # ty: ignore[invalid-method-override]  # Mirrors the stdlib signature.
        self,
        message_format: str,
        *args: object,
    ) -> None:
        """Silence the server's own request log."""
        del message_format, args


@contextlib.contextmanager
def _serve(
    routes: dict[str, tuple[int, str, bytes]],
) -> cabc.Iterator[_DocumentServer]:
    """Run a loopback HTTP server and yield it with its mutable routes."""
    server = _DocumentServer(("127.0.0.1", 0), _Handler)
    server.routes = routes
    server.requests = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def _base_url(server: _DocumentServer) -> str:
    """Return the server's loopback base URL."""
    host, port = typ.cast("tuple[str, int]", server.server_address[:2])
    return f"http://{host}:{port}"


def _write_bindings(path: pathlib.Path, base_url: str) -> None:
    """Write one evaluator binding file targeting the loopback server."""
    path.write_text(
        "\n".join((
            "schema_version: 1",
            "evaluators:",
            "  - name: pedante",
            f"    openapi_uri: {base_url}/docs/openapi.json",
            "    allowed_origins:",
            f"      - {base_url}",
            "    plan: metered",
            "    subject:",
            "      provider_name: pedante-service",
            "      model: default",
            "      operation: evaluate",
            "    sla_operation:",
            "      path: /evaluations",
            "      method: post",
            "",
        )),
        encoding="utf-8",
    )


def _config(tmp_path: pathlib.Path, cards: pathlib.Path) -> RuntimeConfig:
    """Build a runtime configuration using a temporary pricing directory."""
    return RuntimeConfig(
        database_url="postgresql+psycopg://unused",
        source_intake_object_store_root=tmp_path,
        llm_base_url=None,
        llm_api_key=None,
        draft_model="draft-model",
        pricing_snapshot_directory=cards,
        authorization_bearer_token="test-token",  # ruff: ignore[hardcoded-password-func-arg]  # Local-only test token.
        authorization_principal_id="test-principal",
        generation_source_limits=GenerationSourceLimits(),
    )


def _routes(plans_bytes: bytes) -> dict[str, tuple[int, str, bytes]]:
    """Return routes serving the OpenAPI and metered plans documents."""
    return {
        "/docs/openapi.json": (200, "application/json", _OPENAPI.encode("utf-8")),
        "/sla/metered-plans.yaml": (200, "application/yaml", plans_bytes),
    }


@pytest.mark.asyncio
# pylint: disable-next=too-many-locals  # Scenario spans server, bindings, runtime, and ledger assertions.
async def test_loopback_discovery_stores_verbatim_and_dedupes_across_restarts(  # ruff: ignore[too-many-locals]  # Scenario spans server, bindings, runtime, and ledger assertions.
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    session_factory: SessionFactory,
) -> None:
    """Relative discovery stores bytes verbatim and dedupes across restarts."""
    fixture_bytes = (_FIXTURES / "metered-plans.yaml").read_bytes()
    assert b"\r\n" in fixture_bytes, "fixture must contain CRLF"
    assert any(byte > 127 for byte in fixture_bytes), "fixture must be non-ASCII"
    cards = tmp_path / "cards"
    cards.mkdir()
    bindings = tmp_path / "bindings.yaml"
    metrics = RecordingMetrics()

    with _serve(_routes(fixture_bytes)) as server:
        base_url = _base_url(server)
        _write_bindings(bindings, base_url)
        monkeypatch.setenv("PRICING_EVALUATOR_BINDINGS", str(bindings))
        runtime = _build_pricing_runtime(
            _config(tmp_path, cards),
            session_factory,
            metrics,
            NoopTracer(),
            autostart=False,
        )

        await runtime.refresher.run_pass()

        snapshot = await runtime.catalogue.resolve(_SUBJECT)
        assert snapshot.source_document is not None, (
            "a discovered snapshot must carry its source document"
        )
        assert snapshot.source_document.content.encode("utf-8") == fixture_bytes, (
            "the plans document must be stored byte for byte"
        )
        metadata = snapshot.source_metadata
        assert metadata["openapi_uri"] == f"{base_url}/docs/openapi.json", (
            "configured OpenAPI URI must be recorded"
        )
        assert metadata["sla_uri"] == f"{base_url}/sla/metered-plans.yaml", (
            "resolved relative reference must be recorded"
        )
        assert metadata["sla4oai_plan"] == "metered", "plan name must be recorded"
        assert metadata["sla4oai_path"] == "/evaluations", "path must be recorded"
        assert metadata["sla4oai_method"] == "post", "method must be recorded"
        assert snapshot.rates["requests"].amount_minor == 1, (
            "0.01 USD per request must be one minor unit"
        )
        assert server.requests == [
            "/docs/openapi.json",
            "/sla/metered-plans.yaml",
        ], "only the OpenAPI and plans documents may be requested"
        async with session_factory() as session:
            count = await session.scalar(
                sa.select(sa.func.count()).select_from(PricingSnapshotRecord)
            )
        assert count == 1, "the first discovery must store one revision"

        await runtime.refresher.run_pass()
        restarted = _build_pricing_runtime(
            _config(tmp_path, cards),
            session_factory,
            metrics,
            NoopTracer(),
            autostart=False,
        )
        force_refresher_due(runtime.refresher)
        await runtime.refresher.run_pass()
        await restarted.refresher.run_pass()
        async with session_factory() as session:
            count_after = await session.scalar(
                sa.select(sa.func.count()).select_from(PricingSnapshotRecord)
            )
        assert count_after == 1, "unchanged rediscovery and restart must store nothing"

        changed = fixture_bytes.replace(b"cost: 0.01", b"cost: 0.02")
        server.routes.update(_routes(changed))
        force_refresher_due(restarted.refresher)
        await restarted.refresher.run_pass()
        ledger = SqlAlchemyPricingRevisionLedger(session_factory)
        revisions = await ledger.revisions(_SUBJECT)
        assert len(revisions) == 2, "changed pricing content must store a revision"
        first, second = revisions
        assert first.snapshot.effective_from is None, (
            "the first revision must be undated"
        )
        assert second.snapshot.effective_from == second.snapshot.retrieved_at, (
            "the changed revision must be dated at its fetch instant"
        )
        old = await restarted.catalogue.resolve(
            _SUBJECT,
            at=first.snapshot.retrieved_at,
        )
        new = await restarted.catalogue.resolve(
            _SUBJECT,
            at=second.snapshot.effective_from,
        )
        assert old.rates["requests"].amount_minor == 1, (
            "an instant before the change must select the old revision"
        )
        assert new.rates["requests"].amount_minor == 2, (
            "an instant at the change must select the new revision"
        )


@pytest.mark.asyncio
async def test_loopback_transient_and_permanent_failures_update_state(  # ruff: ignore[too-many-locals]  # Scenario spans server, bindings, runtime, and refusal assertions.
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    session_factory: SessionFactory,
) -> None:
    """Transient failures keep serving; permanent refusals refuse new instants."""
    import datetime as dt

    fixture_bytes = (_FIXTURES / "metered-plans.yaml").read_bytes()
    cards = tmp_path / "cards"
    cards.mkdir()
    bindings = tmp_path / "bindings.yaml"
    metrics = RecordingMetrics()

    with _serve(_routes(fixture_bytes)) as server:
        base_url = _base_url(server)
        _write_bindings(bindings, base_url)
        monkeypatch.setenv("PRICING_EVALUATOR_BINDINGS", str(bindings))
        runtime = _build_pricing_runtime(
            _config(tmp_path, cards),
            session_factory,
            metrics,
            NoopTracer(),
            autostart=False,
        )
        await runtime.refresher.run_pass()
        stored = await runtime.catalogue.resolve(_SUBJECT)

        server.routes["/docs/openapi.json"] = (503, "text/plain", b"unavailable")
        force_refresher_due(runtime.refresher)
        await runtime.refresher.run_pass()
        assert await runtime.catalogue.resolve(_SUBJECT) is stored, (
            "a transient failure must keep serving the stored revision"
        )
        outcomes = [
            observation.labels
            for observation in metrics.observations
            if observation.name == "pricing_discovery_refresh_total"
        ]
        assert {
            "binding": "pedante",
            "outcome": "transient",
            "category": "http_transient",
        } in outcomes, "the transient refresh must be counted"

        server.routes.update(_routes(fixture_bytes))
        custom_plans = fixture_bytes.replace(
            b"    quotas:",
            b"    pricing:\r\n      custom: true\r\n      currency: USD\r\n    quotas:",
        )
        server.routes["/sla/metered-plans.yaml"] = (
            200,
            "application/yaml",
            custom_plans,
        )
        before_refusal = dt.datetime.now(dt.UTC)
        for _ in range(3):
            force_refresher_due(runtime.refresher)
            await runtime.refresher.run_pass()
        with pytest.raises(PricingDiscoveryRefusedError) as exc_info:
            await runtime.catalogue.resolve(
                _SUBJECT,
                at=dt.datetime.now(dt.UTC),
            )
        assert exc_info.value.category == "pricing_custom", (
            "custom pricing must be reported as a permanent refusal"
        )
        assert "pedante" in str(exc_info.value), "error must name the binding"
        old = await runtime.catalogue.resolve(_SUBJECT, at=before_refusal)
        assert old.rates["requests"].amount_minor == 1, (
            "an instant before the refusal must keep the old price"
        )


@pytest.mark.asyncio
async def test_runtime_without_bindings_makes_no_http_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    session_factory: SessionFactory,
) -> None:
    """With no bindings, runtime passes never touch the HTTP transport."""
    cards = tmp_path / "cards"
    cards.mkdir()
    monkeypatch.delenv("PRICING_EVALUATOR_BINDINGS", raising=False)
    calls: list[str] = []

    def fail_fetch(
        self: HttpPricingDocumentFetcher,
        uri: str,
        *,
        policy: object,
    ) -> typ.NoReturn:
        """Fail if any code attempts a fetch."""
        del self, policy
        calls.append(uri)
        msg = "HTTP request made without bindings"
        raise AssertionError(msg)

    monkeypatch.setattr(HttpPricingDocumentFetcher, "fetch", fail_fetch)
    runtime = _build_pricing_runtime(
        _config(tmp_path, cards),
        session_factory,
        RecordingMetrics(),
        NoopTracer(),
        autostart=False,
    )

    await runtime.refresher.run_pass()

    assert not calls, "no binding means no HTTP request"

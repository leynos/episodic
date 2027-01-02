"""Loopback end-to-end pricing discovery and runtime lifecycle tests."""

import pathlib
import typing as typ

import pytest
import sqlalchemy as sa

from episodic.api.pricing_runtime import (
    PricingRuntimeDependencies,
    _build_pricing_runtime,
)
from episodic.api.pricing_settings import PricingDiscoverySettings
from episodic.api.runtime_config import RuntimeConfig
from episodic.cost.pricing_catalogue.http_fetcher import HttpPricingDocumentFetcher
from episodic.cost.pricing_discovery_ports import PricingDiscoveryRefusedError
from episodic.cost.pricing_snapshot import PricedService, PricingSubject
from episodic.cost.storage.models import PricingSnapshotRecord
from episodic.cost.storage.pricing_revision_ledger import (
    SqlAlchemyPricingRevisionLedger,
)
from episodic.generation import GenerationSourceLimits
from episodic.observability import NoopTracer, RecordingTracer
from tests.cost_pricing_refresher_support import force_refresher_due
from tests.generation_run_launcher_observation_support import RecordingMetrics
from tests.pricing_document_server_support import (
    serve_documents,
)

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.api.pricing_runtime import _PricingRuntime
    from episodic.cost.pricing_snapshot import PricingSnapshot
    from tests.pricing_document_server_support import DocumentServer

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


def _config(
    tmp_path: pathlib.Path,
    cards: pathlib.Path,
    bindings: pathlib.Path | None = None,
) -> RuntimeConfig:
    """Build a runtime configuration using temporary pricing paths."""
    return RuntimeConfig(
        database_url="postgresql+psycopg://unused",
        source_intake_object_store_root=tmp_path,
        llm_base_url=None,
        llm_api_key=None,
        draft_model="draft-model",
        pricing_snapshot_directory=cards,
        authorization_bearer_token="test-token",  # ruff: ignore[hardcoded-password-argument]  # Local-only test token.
        authorization_principal_id="test-principal",
        generation_source_limits=GenerationSourceLimits(),
        pricing_discovery=PricingDiscoverySettings(bindings_file=bindings),
    )


def _routes(plans_bytes: bytes) -> dict[str, tuple[int, str, bytes]]:
    """Return routes serving the OpenAPI and metered plans documents."""
    return {
        "/docs/openapi.json": (200, "application/json", _OPENAPI.encode("utf-8")),
        "/sla/metered-plans.yaml": (200, "application/yaml", plans_bytes),
    }


async def _shutdown(runtimes: list[_PricingRuntime]) -> None:
    """Await shutdown hooks for composed runtimes in reverse order."""
    for runtime in reversed(runtimes):
        for hook in runtime.shutdown_hooks:
            await hook()


def _assert_runtime_observability(
    tracer: RecordingTracer,
    metrics: RecordingMetrics,
    base_url: str,
) -> None:
    """Assert spans and latency cover the runtime discovery boundaries."""
    assert [span.name for span in tracer.spans[:5]] == [
        "pricing_discovery.refresh_pass",
        "pricing_revision.revisions",
        "pricing_discovery.discover",
        "pricing_discovery.fetch",
        "pricing_discovery.fetch",
    ], "the runtime must trace passes, revision loads, bindings, and fetches"
    attributes = " ".join(repr(span.attributes) for span in tracer.spans)
    assert base_url not in attributes, (
        "span attributes must not expose the loopback origin"
    )
    for path in ("/docs/openapi.json", "/sla/metered-plans.yaml"):
        assert path not in attributes, "span attributes must not expose document paths"
    latency_names = {
        item.name for item in metrics.observations if item.kind == "latency_ms"
    }
    assert latency_names >= {
        "pricing_discovery.refresh_pass.latency_ms",
        "pricing_discovery.discover.latency_ms",
        "pricing_discovery.fetch.latency_ms",
    }, "the runtime must emit latency for every traced boundary"


def _assert_first_discovery(
    snapshot: PricingSnapshot,
    fixture_bytes: bytes,
    base_url: str,
    server: DocumentServer,
) -> None:
    """Assert the first discovery stored the plans verbatim with provenance."""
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


async def _snapshot_count(session_factory: SessionFactory) -> int:
    """Return the stored pricing snapshot row count."""
    async with session_factory() as session:
        count = await session.scalar(
            sa.select(sa.func.count()).select_from(PricingSnapshotRecord)
        )
    assert count is not None, "count query must return a value"
    return int(count)


async def _assert_changed_revision(
    restarted: _PricingRuntime,
    session_factory: SessionFactory,
) -> None:
    """Assert the changed plan stored a dated second revision with old prices."""
    ledger = SqlAlchemyPricingRevisionLedger(session_factory)
    revisions = await ledger.revisions(_SUBJECT)
    assert len(revisions) == 2, "changed pricing content must store a revision"
    first, second = revisions
    assert first.snapshot.effective_from is None, "the first revision must be undated"
    assert second.snapshot.effective_from == second.snapshot.retrieved_at, (
        "the changed revision must be dated at its fetch instant"
    )
    old = await restarted.catalogue.resolve(_SUBJECT, at=first.snapshot.retrieved_at)
    new = await restarted.catalogue.resolve(_SUBJECT, at=second.snapshot.effective_from)
    assert old.rates["requests"].amount_minor == 1, (
        "an instant before the change must select the old revision"
    )
    assert new.rates["requests"].amount_minor == 2, (
        "an instant at the change must select the new revision"
    )


@pytest.mark.asyncio
async def test_loopback_discovery_stores_verbatim_and_dedupes_across_restarts(  # ruff: ignore[too-many-locals]  # Scenario spans server, bindings, two runtimes, and assertions.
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
    tracer = RecordingTracer()

    with serve_documents(_routes(fixture_bytes)) as server:
        runtimes: list[_PricingRuntime] = []
        try:
            _write_bindings(bindings, server.base_url)
            dependencies = PricingRuntimeDependencies(
                session_factory, metrics, tracer, autostart=False
            )
            runtime = _build_pricing_runtime(
                _config(tmp_path, cards, bindings), dependencies
            )
            runtimes.append(runtime)
            await runtime.refresher.run_pass()
            _assert_runtime_observability(tracer, metrics, server.base_url)
            snapshot = await runtime.catalogue.resolve(_SUBJECT)
            _assert_first_discovery(snapshot, fixture_bytes, server.base_url, server)
            assert await _snapshot_count(session_factory) == 1, (
                "the first discovery must store one revision"
            )

            await runtime.refresher.run_pass()
            restarted = _build_pricing_runtime(
                _config(tmp_path, cards, bindings), dependencies
            )
            runtimes.append(restarted)
            force_refresher_due(runtime.refresher)
            await runtime.refresher.run_pass()
            await restarted.refresher.run_pass()
            assert await _snapshot_count(session_factory) == 1, (
                "unchanged rediscovery and restart must store nothing"
            )

            changed = fixture_bytes.replace(b"cost: 0.01", b"cost: 0.02")
            server.routes.update(_routes(changed))
            force_refresher_due(restarted.refresher)
            await restarted.refresher.run_pass()
            await _assert_changed_revision(restarted, session_factory)
        finally:
            await _shutdown(runtimes)


async def _assert_transient_failure_serves_stored_revision(
    runtime: _PricingRuntime,
    server: DocumentServer,
    metrics: RecordingMetrics,
) -> None:
    """Make the OpenAPI route transient and assert the stored revision remains."""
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


async def _assert_permanent_refusal_keeps_old_instants(
    runtime: _PricingRuntime,
    server: DocumentServer,
    fixture_bytes: bytes,
) -> None:
    """Republish custom pricing and assert new instants refuse while old ones price."""
    import datetime as dt

    server.routes.update(_routes(fixture_bytes))
    custom_block = (
        b"    pricing:\r\n      custom: true\r\n      currency: USD\r\n    quotas:"
    )
    custom_plans = fixture_bytes.replace(b"    quotas:", custom_block)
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
        await runtime.catalogue.resolve(_SUBJECT, at=dt.datetime.now(dt.UTC))
    assert exc_info.value.category == "pricing_custom", (
        "custom pricing must be reported as a permanent refusal"
    )
    assert "pedante" in str(exc_info.value), "error must name the binding"
    old = await runtime.catalogue.resolve(_SUBJECT, at=before_refusal)
    assert old.rates["requests"].amount_minor == 1, (
        "an instant before the refusal must keep the old price"
    )


@pytest.mark.asyncio
async def test_loopback_transient_and_permanent_failures_update_state(
    tmp_path: pathlib.Path,
    session_factory: SessionFactory,
) -> None:
    """Transient failures keep serving; permanent refusals refuse new instants."""
    fixture_bytes = (_FIXTURES / "metered-plans.yaml").read_bytes()
    cards = tmp_path / "cards"
    cards.mkdir()
    bindings = tmp_path / "bindings.yaml"
    metrics = RecordingMetrics()

    with serve_documents(_routes(fixture_bytes)) as server:
        _write_bindings(bindings, server.base_url)
        runtime = _build_pricing_runtime(
            _config(tmp_path, cards, bindings),
            PricingRuntimeDependencies(
                session_factory, metrics, NoopTracer(), autostart=False
            ),
        )
        runtimes = [runtime]
        try:
            await runtime.refresher.run_pass()
            await _assert_transient_failure_serves_stored_revision(
                runtime, server, metrics
            )
            await _assert_permanent_refusal_keeps_old_instants(
                runtime, server, fixture_bytes
            )
        finally:
            await _shutdown(runtimes)


@pytest.mark.asyncio
async def test_runtime_without_bindings_makes_no_http_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
    session_factory: SessionFactory,
) -> None:
    """With no bindings, runtime passes never touch the HTTP transport."""
    cards = tmp_path / "cards"
    cards.mkdir()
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
        PricingRuntimeDependencies(
            session_factory, RecordingMetrics(), NoopTracer(), autostart=False
        ),
    )
    try:
        await runtime.refresher.run_pass()
    finally:
        await _shutdown([runtime])

    assert not calls, "no binding means no HTTP request"

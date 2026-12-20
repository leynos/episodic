"""Shared state and helpers for pricing-source discovery BDD scenarios.

The helpers compose the real runtime, revision ledger, recorder, and loopback
document servers so the step module stays declarative while each scenario
exercises production code end to end.
"""

import dataclasses as dc
import datetime as dt
import json
import pathlib
import typing as typ

from episodic.api.pricing_runtime import (
    PricingRuntimeDependencies,
    _build_pricing_runtime,
    _PricingRuntime,
)
from episodic.api.pricing_settings import PricingDiscoverySettings
from episodic.api.runtime_config import RuntimeConfig
from episodic.cost.engine import PricingEngine
from episodic.cost.pricing_snapshot import (
    PricedService,
    PricingSnapshot,
    PricingSubject,
)
from episodic.cost.recorder import CostProviderOperation, CostRecorder
from episodic.cost.storage import (
    SqlAlchemyCostLedgerStore,
    SqlAlchemyPricingSnapshotStore,
)
from episodic.generation import GenerationSourceLimits
from episodic.observability import NoopTracer
from tests.cost_pricing_refresher_support import force_refresher_due
from tests.generation_run_launcher_observation_support import RecordingMetrics
from tests.pricing_document_server_support import (
    DocumentServer,
    create_document_server,
)
from tests.steps.pricing_snapshots_support import (
    BILLING_PERIOD,
    LLM_RUN_ID,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import subprocess
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.cost.primitives import PricingSnapshotId
    from tests.cost_pricing_refresh_test_support import CaptureLogger
    from tests.steps.pricing_snapshots_support import RecordedCall

    type SessionFactory = async_sessionmaker[AsyncSession]

_FIXTURES = pathlib.Path(__file__).parents[1] / "fixtures" / "sla4oai"
METERED_PLANS = (_FIXTURES / "metered-plans.yaml").read_bytes()
DRAFT_PLANS = (_FIXTURES / "draft-1-0-plans.yaml").read_bytes()
OPENAPI_PATH = "/docs/openapi.json"
PLANS_PATH = "/docs/sla/plans.yaml"
EVALUATOR_SUBJECT = PricingSubject(
    service_kind=PricedService.HELPER_SERVICE,
    provider_name="pedante-service",
    model="default",
    operation="evaluate",
)
EVALUATOR_OPERATION = CostProviderOperation(
    service_kind=PricedService.HELPER_SERVICE,
    provider_name="pedante-service",
    model="default",
    operation="evaluate",
)
NEW_RUN_ID = "bdd-evaluator-run"
PRE_CHANGE_RUN_ID = "bdd-before-change-run"
AFTER_CHANGE_RUN_ID = "bdd-after-change-run"
PRE_REFUSAL_RUN_ID = "bdd-before-refusal-run"
_OPENAPI_PREFIX = (
    '{"openapi": "3.0.3", "info": {"title": "Pedante", "version": "1.0.0", "x-sla": '
)
_OPENAPI_SUFFIX = (
    '}, "paths": {"/evaluations": {"post": {"responses": '
    '{"200": {"description": "Accepted"}}}}}}'
)


@dc.dataclass(slots=True)
class PricingDiscoveryContext:
    """State shared between the pricing-source discovery BDD steps."""

    directory: pathlib.Path
    session_factory: SessionFactory
    bindings_path: pathlib.Path
    pricing_discovery: PricingDiscoverySettings = dc.field(
        default_factory=PricingDiscoverySettings
    )
    run_id: str = LLM_RUN_ID
    usage: dict[str, int] = dc.field(default_factory=dict)
    recorded: RecordedCall | None = None
    snapshot: PricingSnapshot | None = None
    stored: PricingSnapshot | None = None
    stored_snapshot_id: PricingSnapshotId | None = None
    process: subprocess.Popen[str] | None = None
    base_url: str = ""
    stderr_file: typ.TextIO | None = None
    metrics: RecordingMetrics = dc.field(default_factory=RecordingMetrics)
    logs: CaptureLogger | None = None
    runtime: _PricingRuntime | None = None
    runtimes: list[_PricingRuntime] = dc.field(default_factory=list)
    servers: list[DocumentServer] = dc.field(default_factory=list)
    server: DocumentServer | None = None
    second_server: DocumentServer | None = None
    primary_base_url: str = ""
    second_base_url: str = ""
    plans_bytes: bytes = b""
    plan_name: str = "metered"
    noted_snapshot_id: uuid.UUID | None = None
    captured_at: dt.datetime | None = None


def openapi_document(reference: str) -> bytes:
    """Build an OpenAPI document whose info.x-sla names *reference*."""
    return (_OPENAPI_PREFIX + json.dumps(reference) + _OPENAPI_SUFFIX).encode("utf-8")


def included_quota_plans(plan: str) -> bytes:
    """Build a research-dialect document whose *plan* includes 20 requests."""
    return (
        "context:\n"
        "  id: pedante-service-plans\n"
        '  version: "0.10"\n'
        "  type: plans\n"
        "pricing:\n"
        "  currency: USD\n"
        "plans:\n"
        f"  {plan}:\n"
        "    quotas:\n"
        "      /evaluations:\n"
        "        post:\n"
        "          requests:\n"
        "            - max: 20\n"
        "              period: {amount: 1, unit: second}\n"
        "              cost:\n"
        "                overage:\n"
        "                  overage: 1\n"
        "                  cost: 0.01\n"
    ).encode()


def custom_pricing_plans() -> bytes:
    """Return the metered fixture republished with unsupported custom pricing."""
    return METERED_PLANS.replace(
        b"    quotas:",
        b"    pricing:\r\n      custom: true\r\n      currency: USD\r\n    quotas:",
    )


def changed_price_plans(new_price: bytes) -> bytes:
    """Return the metered fixture with its request price replaced."""
    return METERED_PLANS.replace(b"cost: 0.01", b"cost: " + new_price)


def start_document_server(
    context: PricingDiscoveryContext,
    routes: cabc.Mapping[str, tuple[int, str, bytes]],
) -> DocumentServer:
    """Start a route-configured server and register it for teardown."""
    server = create_document_server(routes)
    server.start()
    context.servers.append(server)
    return server


def start_relative_evaluator(
    context: PricingDiscoveryContext,
    *,
    plans: bytes = METERED_PLANS,
    reference: str = "./sla/plans.yaml",
) -> DocumentServer:
    """Serve an OpenAPI document and relative plans document on one origin."""
    server = start_document_server(
        context,
        {
            OPENAPI_PATH: (200, "application/json", openapi_document(reference)),
            PLANS_PATH: (200, "application/yaml", plans),
        },
    )
    context.server = server
    context.primary_base_url = server.base_url
    context.plans_bytes = plans
    return server


def start_second_origin_evaluator(context: PricingDiscoveryContext) -> None:
    """Serve OpenAPI on one origin and its referenced plans on a second."""
    second = start_document_server(
        context,
        {PLANS_PATH: (200, "application/yaml", METERED_PLANS)},
    )
    context.second_server = second
    context.second_base_url = second.base_url
    primary = start_document_server(
        context,
        {
            OPENAPI_PATH: (
                200,
                "application/json",
                openapi_document(f"{second.base_url}{PLANS_PATH}"),
            ),
        },
    )
    context.server = primary
    context.primary_base_url = primary.base_url
    context.plans_bytes = METERED_PLANS


@dc.dataclass(frozen=True, slots=True)
class BindingSpec:
    """Plan, subject operation, and allowed origins for one binding file."""

    plan: str
    operation: str = "evaluate"
    allowed_origins: cabc.Sequence[str] | None = None


def configure_binding(
    context: PricingDiscoveryContext,
    spec: BindingSpec,
) -> None:
    """Write the binding file and record it in the runtime settings."""
    plan = spec.plan
    operation = spec.operation
    origins = (
        (context.primary_base_url,)
        if spec.allowed_origins is None
        else tuple(spec.allowed_origins)
    )
    lines = [
        "schema_version: 1",
        "evaluators:",
        "  - name: pedante",
        f"    openapi_uri: {context.primary_base_url}{OPENAPI_PATH}",
        "    allowed_origins:",
        *(f"      - {origin}" for origin in origins),
        f"    plan: {plan}",
        "    subject:",
        "      provider_name: pedante-service",
        "      model: default",
        f"      operation: {operation}",
        "    sla_operation:",
        "      path: /evaluations",
        "      method: post",
        "",
    ]
    context.bindings_path.write_text("\n".join(lines), encoding="utf-8")
    context.pricing_discovery = PricingDiscoverySettings(
        bindings_file=context.bindings_path
    )


def _require_runtime(context: PricingDiscoveryContext) -> _PricingRuntime:
    """Return the active runtime or fail if the API has not started."""
    assert context.runtime is not None, "the API runtime must be started"
    return context.runtime


def _runtime_config(context: PricingDiscoveryContext) -> RuntimeConfig:
    """Build a runtime configuration for the scenario's temporary paths."""
    return RuntimeConfig(
        database_url="postgresql+psycopg://unused",
        source_intake_object_store_root=context.bindings_path.parent,
        llm_base_url=None,
        llm_api_key=None,
        draft_model="draft-model",
        pricing_snapshot_directory=context.directory,
        authorization_bearer_token="test-token",  # ruff: ignore[hardcoded-password-func-arg]  # Local-only test token.
        authorization_principal_id="test-principal",
        generation_source_limits=GenerationSourceLimits(),
        pricing_discovery=context.pricing_discovery,
    )


async def start_api_process(context: PricingDiscoveryContext) -> None:
    """Build a fresh API pricing runtime and complete one refresher pass."""
    runtime = _build_pricing_runtime(
        _runtime_config(context),
        PricingRuntimeDependencies(
            context.session_factory, context.metrics, NoopTracer(), autostart=False
        ),
    )
    context.runtime = runtime
    context.runtimes.append(runtime)
    force_refresher_due(runtime.refresher)
    await runtime.refresher.run_pass()


async def run_refresher_pass(context: PricingDiscoveryContext) -> None:
    """Make the configured bindings due and complete one refresher pass."""
    runtime = _require_runtime(context)
    force_refresher_due(runtime.refresher)
    await runtime.refresher.run_pass()


@dc.dataclass(frozen=True, slots=True)
class DiscoverSpec:
    """Plan, plans document, and pinning choice for one discovery setup."""

    plan: str = "metered"
    plans: bytes = METERED_PLANS


async def discover_plan(
    context: PricingDiscoveryContext,
    spec: DiscoverSpec | None = None,
) -> None:
    """Publish, bind, discover, and optionally pin one evaluator plan."""
    chosen = DiscoverSpec() if spec is None else spec
    start_relative_evaluator(context, plans=chosen.plans)
    context.plans_bytes = chosen.plans
    context.plan_name = chosen.plan
    configure_binding(context, BindingSpec(plan=chosen.plan))
    context.captured_at = dt.datetime.now(dt.UTC)
    await start_api_process(context)
    context.stored = await resolve_evaluator(context)


async def resolve_evaluator(
    context: PricingDiscoveryContext,
    *,
    at: dt.datetime | None = None,
) -> PricingSnapshot:
    """Resolve the bound evaluator subject from the active runtime."""
    return await _require_runtime(context).catalogue.resolve(EVALUATOR_SUBJECT, at=at)


async def _pin_evaluator(
    session: AsyncSession,
    context: PricingDiscoveryContext,
    run_id: str,
) -> None:
    """Pin the evaluator operation for *run_id* in one session."""
    recorder = build_recorder(context, session)
    await recorder.pin_run_pricing(
        run_id,
        (EVALUATOR_OPERATION,),
        BILLING_PERIOD,
    )


async def pin_evaluator_run(context: PricingDiscoveryContext, run_id: str) -> None:
    """Pin one generation run to the evaluator's current revision."""
    async with context.session_factory() as session:
        await _pin_evaluator(session, context, run_id)
        await session.commit()


def build_recorder(
    context: PricingDiscoveryContext, session: AsyncSession
) -> CostRecorder:
    """Build a real recorder over the runtime's discovering catalogue."""
    runtime = _require_runtime(context)
    return CostRecorder(
        ledger=SqlAlchemyCostLedgerStore(session),
        snapshots=SqlAlchemyPricingSnapshotStore(session),
        pricing_catalogue=runtime.catalogue,
        pricing_engine=PricingEngine(),
    )

"""Shared state and helpers for pricing-source discovery BDD scenarios.

The helpers compose the real runtime, revision ledger, recorder, and loopback
document servers so the step module stays declarative while each scenario
exercises production code end to end.
"""

import dataclasses as dc
import datetime as dt
import typing as typ

from episodic.api.pricing_runtime import (
    PricingRuntimeDependencies,
    _build_pricing_runtime,
    _PricingRuntime,
)
from episodic.api.pricing_settings import PricingDiscoverySettings
from episodic.api.runtime_config import RuntimeConfig
from episodic.cost.engine import PricingEngine
from episodic.cost.recorder import CostRecorder
from episodic.cost.storage import (
    SqlAlchemyCostLedgerStore,
    SqlAlchemyPricingSnapshotStore,
)
from episodic.generation import GenerationSourceLimits
from episodic.observability import NoopTracer
from tests.cost_pricing_refresher_support import force_refresher_due
from tests.pricing_document_server_support import (
    DocumentServer,
    create_document_server,
)
from tests.steps.pricing_snapshots_support import BILLING_PERIOD
from tests.steps.pricing_source_discovery_documents import (
    METERED_PLANS,
    openapi_document,
)
from tests.steps.pricing_source_discovery_fixtures import (
    EVALUATOR_OPERATION,
    EVALUATOR_SUBJECT,
    OPENAPI_PATH,
    PLANS_PATH,
    PricingDiscoveryContext,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncSession

    from episodic.cost.pricing_snapshot import PricingSnapshot


def start_document_server(
    context: PricingDiscoveryContext,
    routes: cabc.Mapping[str, tuple[int, str, bytes]],
) -> DocumentServer:
    """Start a route-configured server and register it for teardown.

    Parameters
    ----------
    context : PricingDiscoveryContext
        Scenario context that owns the list of servers to close.
    routes : collections.abc.Mapping[str, tuple[int, str, bytes]]
        Path-to-(status, content type, body) routes served by the server.

    Returns
    -------
    DocumentServer
        Started loopback server registered in ``context.servers``.
    """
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
    """Serve an OpenAPI document and relative plans document on one origin.

    Parameters
    ----------
    context : PricingDiscoveryContext
        Scenario context updated with the server and primary origin.
    plans : bytes, optional
        Plans document body served at the relative reference; defaults to the
        metered fixture.
    reference : str, optional
        Reference placed in ``info.x-sla``; defaults to a relative plans path.

    Returns
    -------
    DocumentServer
        Started primary server serving both documents.
    """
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
    """Serve OpenAPI on one origin and its referenced plans on a second.

    Parameters
    ----------
    context : PricingDiscoveryContext
        Scenario context updated with both servers and origins.
    """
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
    """Plan, subject operation, and allowed origins for one binding file.

    Attributes
    ----------
    plan : str
        Plan name selected in the plans document.
    operation : str, optional
        Subject operation written to the binding; defaults to ``evaluate``.
    allowed_origins : collections.abc.Sequence[str] | None, optional
        Override allow-list; when omitted the primary server origin is used.
    """

    plan: str
    operation: str = "evaluate"
    allowed_origins: cabc.Sequence[str] | None = None


def configure_binding(
    context: PricingDiscoveryContext,
    spec: BindingSpec,
) -> None:
    """Write the binding file and record it in the runtime settings.

    Parameters
    ----------
    context : PricingDiscoveryContext
        Scenario context receiving the bindings path and discovery settings.
    spec : BindingSpec
        Plan, operation, and allowed-origin choice for the binding.
    """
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
        authorization_bearer_token="test-token",  # ruff: ignore[hardcoded-password-argument]  # Local-only test token.
        authorization_principal_id="test-principal",
        generation_source_limits=GenerationSourceLimits(),
        pricing_discovery=context.pricing_discovery,
    )


async def start_api_process(context: PricingDiscoveryContext) -> None:
    """Build a fresh API pricing runtime and complete one refresher pass.

    Parameters
    ----------
    context : PricingDiscoveryContext
        Scenario context receiving the newly composed runtime.
    """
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
    """Make the configured bindings due and complete one refresher pass.

    Parameters
    ----------
    context : PricingDiscoveryContext
        Scenario context whose active runtime should run one pass.
    """
    runtime = _require_runtime(context)
    force_refresher_due(runtime.refresher)
    await runtime.refresher.run_pass()


@dc.dataclass(frozen=True, slots=True)
class DiscoverSpec:
    """Plan, plans document, and pinning choice for one discovery setup.

    Attributes
    ----------
    plan : str, optional
        Plan name selected in the plans document; defaults to ``metered``.
    plans : bytes, optional
        Plans document published by the evaluator; defaults to the metered
        fixture.
    """

    plan: str = "metered"
    plans: bytes = METERED_PLANS


async def discover_plan(
    context: PricingDiscoveryContext,
    spec: DiscoverSpec | None = None,
) -> None:
    """Publish, bind, discover, and optionally pin one evaluator plan.

    Parameters
    ----------
    context : PricingDiscoveryContext
        Scenario context populated with the served plan and discovered
        snapshot.
    spec : DiscoverSpec | None, optional
        Plan choice and document bytes; defaults to the metered fixture.
    """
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
    """Resolve the bound evaluator subject from the active runtime.

    Parameters
    ----------
    context : PricingDiscoveryContext
        Scenario context holding the started API runtime.
    at : datetime.datetime | None, optional
        Capture instant used for effective-date selection; defaults to the
        catalogue's current instant.

    Returns
    -------
    PricingSnapshot
        Snapshot selected for the evaluator subject at ``at``.
    """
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
    """Pin one generation run to the evaluator's current revision.

    Parameters
    ----------
    context : PricingDiscoveryContext
        Scenario context holding the runtime and session factory.
    run_id : str
        Generation run identifier whose pricing should be pinned.
    """
    async with context.session_factory() as session:
        await _pin_evaluator(session, context, run_id)
        await session.commit()


def build_recorder(
    context: PricingDiscoveryContext, session: AsyncSession
) -> CostRecorder:
    """Build a real recorder over the runtime's discovering catalogue.

    Parameters
    ----------
    context : PricingDiscoveryContext
        Scenario context holding the started API runtime.
    session : sqlalchemy.ext.asyncio.AsyncSession
        Session backing the ledger and snapshot stores.

    Returns
    -------
    CostRecorder
        Recorder wired to the runtime's catalogue and pricing engine.
    """
    runtime = _require_runtime(context)
    return CostRecorder(
        ledger=SqlAlchemyCostLedgerStore(session),
        snapshots=SqlAlchemyPricingSnapshotStore(session),
        pricing_catalogue=runtime.catalogue,
        pricing_engine=PricingEngine(),
    )

"""Shared constants and scenario context for pricing-source discovery BDD tests.

Keeping the context dataclass and document constants in this module lets the
step-support module re-export them while staying within the repository's
file-size limit.
"""

import dataclasses as dc
import pathlib
import typing as typ

from episodic.api.pricing_settings import PricingDiscoverySettings
from episodic.cost.pricing_snapshot import PricedService, PricingSubject
from episodic.cost.recorder import CostProviderOperation
from tests.generation_run_launcher_observation_support import RecordingMetrics
from tests.steps.pricing_snapshots_support import LLM_RUN_ID

if typ.TYPE_CHECKING:
    import datetime as dt
    import subprocess
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.api.pricing_runtime import _PricingRuntime
    from episodic.cost.pricing_snapshot import PricingSnapshot
    from episodic.cost.primitives import PricingSnapshotId
    from tests.cost_pricing_refresh_test_support import CaptureLogger
    from tests.pricing_document_server_support import DocumentServer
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

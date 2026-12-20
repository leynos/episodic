"""Support for the generation-run recovery behavioural scenarios."""

import contextlib
import dataclasses as dc
import pathlib
import typing as typ

import httpx
import sqlalchemy as sa

from episodic.canonical.generation_graph_ports import QualityEvaluatorSet
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.generation_run_liveness import (
    SqlAlchemyGenerationRunLivenessReader,
)
from episodic.cost.engine import PricingEngine
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.recorder import CostRecorder
from episodic.cost.storage import CostLedgerEntryRecord
from episodic.generation.draft_script import (
    LLMDraftScriptGenerator,
    LLMDraftScriptGeneratorConfig,
)
from episodic.generation.launcher_deadline import LeaseSettings
from episodic.generation.run_recovery import (
    DEFAULT_MAX_RECLAIM,
    OBSERVATION_PAGE_SIZE,
    RunRecoveryService,
)
from episodic.generation.run_recovery_coordinator import RecoverySweepCoordinator
from episodic.generation.run_recovery_report import (
    RecoveryMode,
    RecoveryReport,
)
from episodic.llm.openai_adapter import (
    OpenAICompatibleLLMAdapter,
    OpenAICompatibleLLMConfig,
)
from episodic.runtime_providers import utc_now
from tests.generation_run_launcher_support import (
    NOW,
    LauncherOptions,
    launcher,
    prepare_pending_run,
)
from tests.generation_run_quality_support import (
    BlockingQualityEvaluator,
    prepare_pending_qa_gated_run,
)
from tests.generation_run_recovery_service_harness import (
    RecordingAlertPort,
    RecordingHeartbeatPort,
)
from tests.steps.generation_run_recovery_vidaimock import (
    write_provider_config,
    write_response_template,
)
from tests.steps.vidaimock_harness import (
    start_vidaimock_process,
    terminate_process_gracefully,
)

if typ.TYPE_CHECKING:
    import asyncio
    import collections.abc as cabc
    import subprocess
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.domain import CanonicalEpisode, GenerationRunStatus
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.cost.recorder import CostRecorderPort
    from episodic.generation.launcher import InProcessGenerationRunLauncher
    from episodic.generation.launcher_support import ClaimedRun
    from tests.sentry_loopback_support import RecordedRequest

_PRICING_DIRECTORY = (
    pathlib.Path(__file__).resolve().parents[2] / "config/pricing-snapshots"
)
_DRAFT_MODEL = "gpt-4o-mini"


@dc.dataclass(slots=True)
class RecoveryScenarioContext:
    """Hold the provider, launcher, and observations for one scenario."""

    session_factory: async_sessionmaker[AsyncSession]
    runner: asyncio.Runner
    tmp_path: pathlib.Path
    process: subprocess.Popen[str] | None = None
    base_url: str = ""
    stderr_file: typ.TextIO | None = None
    llm_client: httpx.AsyncClient | None = None
    llm_adapter: OpenAICompatibleLLMAdapter | None = None
    launcher: InProcessGenerationRunLauncher | None = None
    run_id: typ.Any = None
    episode_id: typ.Any = None
    provider_requests: int = 0
    fail_first_request: bool = False
    latency_ms: int | None = None
    provider_timeout_seconds: float = 5.0
    max_attempts: int = 1
    max_lease_seconds: float = 30.0
    execution_seconds: float = 2.0
    is_qa_gated: bool = False
    evaluator_timeout_seconds: float = 120.0
    record_costs: bool = False
    alert_port: RecordingAlertPort = dc.field(default_factory=RecordingAlertPort)
    heartbeat_port: RecordingHeartbeatPort = dc.field(
        default_factory=RecordingHeartbeatPort
    )
    report: RecoveryReport | None = None
    run_ids: list[uuid.UUID] = dc.field(default_factory=list)
    page_size: int = OBSERVATION_PAGE_SIZE
    max_reclaim: int = DEFAULT_MAX_RECLAIM
    stale_claimed: ClaimedRun | None = None
    episode_before: CanonicalEpisode | None = None
    stale_error: BaseException | None = None
    command_exit_code: int = 0
    command_report: dict[str, object] | None = None
    alert_dsn: str = ""
    sentry_stack: contextlib.ExitStack = dc.field(default_factory=contextlib.ExitStack)
    use_sweep_command: bool = False
    sentry_requests: list[RecordedRequest] = dc.field(default_factory=list)

    async def record_provider_request(self, request: httpx.Request) -> None:
        """Count a request and force the first one to fail when configured."""
        self.provider_requests += 1
        if self.fail_first_request and self.provider_requests == 1:
            request.headers["X-Mock-Status"] = "500"

    def start_provider(self) -> None:
        """Write the draft fixtures and start the Vidai Mock provider."""
        provider_dir = self.tmp_path / "providers"
        template_dir = self.tmp_path / "templates" / "recovery"
        provider_dir.mkdir(parents=True)
        template_dir.mkdir(parents=True)
        write_provider_config(provider_dir)
        write_response_template(template_dir)
        start_vidaimock_process(
            self,
            self.tmp_path,
            label="the generation-run recovery behavioural test",
            latency_ms=self.latency_ms,
        )
        self.llm_client = httpx.AsyncClient(
            event_hooks={"request": [self.record_provider_request]}
        )
        self.llm_adapter = OpenAICompatibleLLMAdapter(
            config=OpenAICompatibleLLMConfig(
                base_url=self.base_url,
                api_key="test-key",
                max_attempts=self.max_attempts,
                retry_delay_seconds=0.0,
                timeout_seconds=self.provider_timeout_seconds,
            ),
            client=self.llm_client,
        )

    def build_launcher(self) -> InProcessGenerationRunLauncher:
        """Build the launcher wired to the started provider and fixtures."""
        adapter = require(self.llm_adapter, "LLM adapter")
        evaluators = (
            QualityEvaluatorSet(
                (BlockingQualityEvaluator(),),
                evaluator_timeout_seconds=self.evaluator_timeout_seconds,
            )
            if self.is_qa_gated
            else QualityEvaluatorSet(())
        )
        generator = LLMDraftScriptGenerator(
            llm=adapter,
            config=LLMDraftScriptGeneratorConfig(model=_DRAFT_MODEL),
        )
        base = launcher(
            self.session_factory,
            generator,
            options=LauncherOptions(evaluator_set=evaluators),
        )
        overrides: dict[str, object] = {
            "lease": LeaseSettings(
                lease_seconds=self.max_lease_seconds,
                margin_seconds=self.max_lease_seconds - self.execution_seconds,
            ),
        }
        if self.record_costs:
            overrides["cost_recorder_factory"] = _cost_recorder_factory()
        self.launcher = dc.replace(base, **overrides)
        return self.launcher

    def execute_run(self) -> None:
        """Prepare a pending run and execute it to a terminal state."""
        self.start_provider()
        run_launcher = self.build_launcher()
        prepare = (
            prepare_pending_qa_gated_run if self.is_qa_gated else prepare_pending_run
        )
        self.run_id, self.episode_id = self.runner.run(prepare(self.session_factory))
        self.runner.run(run_launcher.launch(self.run_id))
        self.runner.run(run_launcher.drain())

    def load_outcome(self) -> tuple[GenerationRunStatus, str | None]:
        """Return the persisted status and failure category of the run."""
        run_id = require(self.run_id, "run identifier")

        async def _load() -> tuple[GenerationRunStatus, str | None]:
            """Read the run's persisted status and failure category."""
            async with SqlAlchemyUnitOfWork(self.session_factory) as uow:
                run = await uow.generation_runs.get_run(run_id)
            assert run is not None, f"run {run_id} was not persisted"
            return run.status, run.error_category

        return self.runner.run(_load())

    def run_recovery_sweep(
        self,
        *,
        mode: RecoveryMode = RecoveryMode.RECLAIM,
        max_reclaim: int | None = None,
    ) -> RecoveryReport:
        """Run one recovery sweep and return its report."""
        service = RecoverySweepCoordinator(
            service=RunRecoveryService(
                liveness=SqlAlchemyGenerationRunLivenessReader(self.session_factory),
                uow_factory=lambda: SqlAlchemyUnitOfWork(self.session_factory),
                clock=utc_now,
                cost_recorder_factory=_cost_recorder_factory(),
                mode=mode,
                page_size=self.page_size,
                max_reclaim=(self.max_reclaim if max_reclaim is None else max_reclaim),
            ),
            alert_port=self.alert_port,
            heartbeat_port=self.heartbeat_port,
        )
        report = self.runner.run(service.sweep())
        self.report = report
        return report

    def load_ledger_rows(self) -> list[CostLedgerEntryRecord]:
        """Return the cost ledger rows recorded for the run."""
        run_id = require(self.run_id, "run identifier")

        async def _load() -> list[CostLedgerEntryRecord]:
            """Read the run's cost ledger rows."""
            async with self.session_factory() as session:
                rows = await session.execute(
                    sa.select(CostLedgerEntryRecord).where(
                        CostLedgerEntryRecord.workflow_run_id == str(run_id)
                    )
                )
                return list(rows.scalars().all())

        return self.runner.run(_load())

    async def close(self) -> None:
        """Release asynchronous resources owned by the scenario."""
        if self.launcher is not None:
            await self.launcher.shutdown()
        if self.llm_adapter is not None:
            await self.llm_adapter.aclose()
        if self.llm_client is not None:
            await self.llm_client.aclose()

    def tear_down(self) -> None:
        """Release asynchronous resources and stop the Vidai Mock process."""
        try:
            self.runner.run(self.close())
        finally:
            try:
                if self.process is not None:
                    terminate_process_gracefully(self.process, self.stderr_file)
            finally:
                self.sentry_stack.close()


def require[RequiredValue](
    value: RequiredValue | None,
    label: str,
) -> RequiredValue:
    """Return initialized scenario state or fail with a useful assertion."""
    assert value is not None, f"Expected {label} to be initialized."
    return value


def _cost_recorder_factory() -> cabc.Callable[[CanonicalUnitOfWork], CostRecorderPort]:
    """Return a factory building a real cost recorder over the unit of work."""
    catalogue = FilePricingCatalogue(_PRICING_DIRECTORY, now=lambda: NOW)

    def build(uow: CanonicalUnitOfWork) -> CostRecorderPort:
        """Build a recorder bound to the unit of work's cost stores."""
        return CostRecorder(
            ledger=uow.cost_ledger,
            snapshots=uow.pricing_snapshots,
            pricing_catalogue=catalogue,
            pricing_engine=PricingEngine(),
        )

    return build

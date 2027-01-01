"""Cost retention tests for runs that end after generating a draft (INV-COST)."""

import asyncio
import dataclasses as dc
import pathlib
import typing as typ

import pytest
import sqlalchemy as sa

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.generation_graph_ports import QualityEvaluatorSet
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.cost.engine import PricingEngine
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.recorder import CostRecorder
from episodic.cost.storage import CostLedgerEntryRecord, RunPricingPinRecord
from episodic.generation.draft_script import DraftScriptTransientProviderError
from episodic.generation.launcher_deadline import LeaseSettings
from episodic.generation.launcher_support import (
    BillableDraft,
    DraftFailure,
    Failure,
    RunClaim,
)
from tests.generation_run_launcher_support import (
    NOW,
    FailingDraftGenerator,
    LauncherOptions,
    RecordingDraftGenerator,
    draft_result,
    launcher,
    prepare_pending_run,
    valid_tei,
)
from tests.generation_run_quality_support import (
    BlockingQualityEvaluator,
    failing_evaluator,
    passing_evaluator,
    prepare_pending_qa_gated_run,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.generation_run_ports import (
        GenerationRunPort,
        GenerationRunStatusUpdate,
    )
    from episodic.generation.launcher import InProcessGenerationRunLauncher

_PRICING_DIRECTORY = (
    pathlib.Path(__file__).resolve().parents[1] / "config/pricing-snapshots"
)
_CASES: dict[str, tuple[GenerationRunStatus, str | None]] = {
    "no-qa-succeeded": (GenerationRunStatus.SUCCEEDED, None),
    "qa-passed": (GenerationRunStatus.SUCCEEDED, None),
    "qa-escalated": (GenerationRunStatus.FAILED, "qa.escalation_required"),
    "invalid-tei": (GenerationRunStatus.FAILED, "tei.invalid"),
    "deadline": (GenerationRunStatus.FAILED, "launcher.execution_timeout"),
    "cancelled": (GenerationRunStatus.FAILED, "launcher.shutdown"),
}


class _FailingStatusStore:
    """Run store proxy that refuses every terminal status write."""

    def __init__(self, inner: GenerationRunPort) -> None:
        """Wrap the run store whose terminal writes must fail."""
        self._inner = inner

    def __getattr__(self, name: str) -> object:
        """Delegate every other attribute to the inner store."""
        return getattr(self._inner, name)

    async def update_run_status(
        self,
        run_id: uuid.UUID,
        *,
        update: GenerationRunStatusUpdate,
    ) -> object:
        """Refuse terminal transitions, delegating non-terminal ones."""
        if update.status.is_terminal():
            msg = "injected terminal status failure"
            raise RuntimeError(msg)
        return await self._inner.update_run_status(run_id, update=update)


class _FailingStatusUnitOfWork(SqlAlchemyUnitOfWork):
    """Unit of work whose terminal status write fails after costs are written."""

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        """Open the real unit of work and wrap its run store."""
        uow = await super().__aenter__()
        uow.generation_runs = typ.cast(
            "GenerationRunPort",
            _FailingStatusStore(uow.generation_runs),
        )
        return uow


def _cost_recorder_factory() -> cabc.Callable[[SqlAlchemyUnitOfWork], CostRecorder]:
    """Return a factory building a real cost recorder over the unit of work."""
    catalogue = FilePricingCatalogue(_PRICING_DIRECTORY, now=lambda: NOW)

    def build(uow: SqlAlchemyUnitOfWork) -> CostRecorder:
        """Build a recorder bound to the unit of work's cost stores."""
        return CostRecorder(
            ledger=uow.cost_ledger,
            snapshots=uow.pricing_snapshots,
            pricing_catalogue=catalogue,
            pricing_engine=PricingEngine(),
        )

    return build


async def _rows[T](
    session_factory: async_sessionmaker[AsyncSession],
    model: type[T],
    run_id: uuid.UUID,
) -> list[T]:
    """Return the ledger or pin rows recorded for one run."""
    async with session_factory() as session:
        return list(
            (
                await session.execute(
                    sa.select(model).where(sa.column("workflow_run_id") == str(run_id))
                )
            )
            .scalars()
            .all()
        )


async def _ledger_rows(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> list[CostLedgerEntryRecord]:
    """Return the cost ledger rows recorded for one run."""
    return await _rows(session_factory, CostLedgerEntryRecord, run_id)


async def _load_run(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> tuple[GenerationRunStatus, str | None, list[str]]:
    """Return the persisted run's status, category, and event kinds."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        run = await uow.generation_runs.get_run(run_id)
        events = await uow.generation_runs.list_events(run_id)
    assert run is not None, f"run {run_id} was not persisted"
    return run.status, run.error_category, [event.kind for event in events]


@dc.dataclass(frozen=True, slots=True)
class _Setup:
    """Launch configuration for one terminal-path scenario."""

    qa_gated: bool = False
    evaluator_set: QualityEvaluatorSet | None = None
    lease: LeaseSettings | None = None
    shutdown_on: BlockingQualityEvaluator | None = None
    generator_kind: str = "valid"


def _setup(case: str) -> _Setup:
    """Return the launch setup for the named terminal-path case."""
    if case == "qa-passed":
        return _Setup(
            qa_gated=True,
            evaluator_set=QualityEvaluatorSet((passing_evaluator(),)),
        )
    if case == "qa-escalated":
        return _Setup(
            qa_gated=True,
            evaluator_set=QualityEvaluatorSet((failing_evaluator(),)),
        )
    if case == "deadline":
        return _Setup(
            qa_gated=True,
            evaluator_set=QualityEvaluatorSet(
                (BlockingQualityEvaluator(),),
                evaluator_timeout_seconds=60.0,
            ),
            lease=LeaseSettings(lease_seconds=1.0, margin_seconds=0.7),
        )
    if case == "cancelled":
        blocking = BlockingQualityEvaluator()
        return _Setup(
            qa_gated=True,
            evaluator_set=QualityEvaluatorSet(
                (blocking,),
                evaluator_timeout_seconds=30.0,
            ),
            shutdown_on=blocking,
        )
    if case == "invalid-tei":
        return _Setup(generator_kind="invalid-tei")
    return _Setup()


def _generator(setup: _Setup) -> object:
    """Return the draft generator the scenario uses."""
    if setup.generator_kind == "invalid-tei":
        return RecordingDraftGenerator(draft_result("<TEI>broken"))
    return RecordingDraftGenerator(draft_result(valid_tei()))


def _launcher_for(
    session_factory: async_sessionmaker[AsyncSession],
    setup: _Setup,
    *,
    fail_status_writes: bool,
) -> InProcessGenerationRunLauncher:
    """Build a launcher wired to a real cost recorder and fault seam."""
    options = LauncherOptions(
        evaluator_set=(
            QualityEvaluatorSet(())
            if setup.evaluator_set is None
            else setup.evaluator_set
        )
    )
    base = launcher(
        session_factory, typ.cast("typ.Any", _generator(setup)), options=options
    )
    overrides: dict[str, object] = {
        "cost_recorder_factory": _cost_recorder_factory(),
    }
    if setup.lease is not None:
        overrides["lease"] = setup.lease
    if fail_status_writes:
        overrides["uow_factory"] = lambda: _FailingStatusUnitOfWork(session_factory)
    return dc.replace(base, **overrides)


async def _execute(
    session_factory: async_sessionmaker[AsyncSession],
    case: str,
    *,
    fail_status_writes: bool = False,
) -> uuid.UUID:
    """Launch one scenario to completion and return its run identifier."""
    setup = _setup(case)
    if setup.qa_gated:
        run_id, _ = await prepare_pending_qa_gated_run(session_factory)
    else:
        run_id, _ = await prepare_pending_run(session_factory)
    run_launcher = _launcher_for(
        session_factory,
        setup,
        fail_status_writes=fail_status_writes,
    )
    await run_launcher.launch(run_id)
    if setup.shutdown_on is not None:
        await asyncio.wait_for(setup.shutdown_on.started.wait(), timeout=5)
        await run_launcher.shutdown()
    else:
        await run_launcher.drain()
    return run_id


@pytest.mark.asyncio
@pytest.mark.parametrize("case", tuple(_CASES))
async def test_run_ending_after_draft_costs_the_provider_call(
    session_factory: async_sessionmaker[AsyncSession],
    case: str,
) -> None:
    """Every terminal path after a draft records the ledger rows once."""
    run_id = await _execute(session_factory, case)

    status, category, kinds = await _load_run(session_factory, run_id)
    expected_status, expected_category = _CASES[case]
    assert status is expected_status, (case, status, category)
    assert category == expected_category, (case, category)
    assert "draft.generated" in kinds, kinds

    rows = await _rows(session_factory, CostLedgerEntryRecord, run_id)
    assert sorted(row.scope for row in rows) == ["provider_call", "task"], (
        case,
        [row.scope for row in rows],
    )
    provider_rows = [row for row in rows if row.scope == "provider_call"]
    assert len(provider_rows) == 1, provider_rows
    assert provider_rows[0].usage == {"input_tokens": 10, "output_tokens": 20}, (
        provider_rows[0]
    )
    pins = await _rows(session_factory, RunPricingPinRecord, run_id)
    assert len(pins) == 1, (case, pins)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", tuple(_CASES))
async def test_cost_rows_roll_back_with_a_failed_terminal_write(
    session_factory: async_sessionmaker[AsyncSession],
    case: str,
) -> None:
    """A failed terminal write rolls ledger rows back while its draft pin survives."""
    run_id = await _execute(session_factory, case, fail_status_writes=True)

    ledger_rows = await _rows(session_factory, CostLedgerEntryRecord, run_id)
    pin_rows = await _rows(session_factory, RunPricingPinRecord, run_id)
    assert ledger_rows == [], ledger_rows
    assert len(pin_rows) == 1, pin_rows


@pytest.mark.asyncio
async def test_run_failing_before_a_draft_writes_no_ledger_row(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A run that fails before any draft writes no cost ledger entry."""
    run_id, _ = await prepare_pending_run(session_factory)
    run_launcher = dc.replace(
        launcher(
            session_factory,
            FailingDraftGenerator(
                DraftScriptTransientProviderError("provider unavailable")
            ),
        ),
        cost_recorder_factory=_cost_recorder_factory(),
    )

    await run_launcher.launch(run_id)
    await run_launcher.drain()

    status, category, kinds = await _load_run(session_factory, run_id)
    assert status is GenerationRunStatus.FAILED, status
    assert category == "provider.transient", category
    assert "draft.generated" not in kinds, kinds
    rows = await _rows(session_factory, CostLedgerEntryRecord, run_id)
    assert rows == [], rows


@pytest.mark.asyncio
async def test_second_failure_write_after_escalation_adds_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A repeated failure write for a terminal escalated run changes nothing."""
    run_id, _ = await prepare_pending_qa_gated_run(session_factory)
    run_launcher = _launcher_for(
        session_factory,
        _setup("qa-escalated"),
        fail_status_writes=False,
    )
    await run_launcher.launch(run_id)
    await run_launcher.drain()
    before = await _ledger_rows(session_factory, run_id)
    assert len(before) == 2, before

    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        stored_proof = await uow.generation_runs.claim_token_for(run_id)
    assert stored_proof is not None, "the escalated run must still carry a proof"
    failures = run_launcher._components[2]
    result = await failures.record_failure(
        run_id,
        Failure(message="second failure", category="unexpected"),
        claim=RunClaim(proof=stored_proof),
        draft=DraftFailure(BillableDraft(draft_result(valid_tei()))),
    )

    assert result.written is False, result
    after = await _ledger_rows(session_factory, run_id)
    assert len(after) == 2, after

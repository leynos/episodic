"""Storage tests: a run's roll-up totals every recorded draft.

A run can carry more than one ``draft.generated`` event. The ledger keeps the
first roll-up written under a run's idempotency key, so the recovery sweep and
the terminal-transaction reconciliation must record every draft's provider call
first and finalize the roll-up once.
"""

import dataclasses as dc
import datetime as dt
import pathlib  # ruff: ignore[typing-only-standard-library-import] - pytest resolves annotations at collection.
import typing as typ
import uuid

import pytest

from episodic.canonical.generation_claim import ExecutionClaim
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.cost.recorder import CostRecorder
from episodic.cost.storage import (  # ruff: ignore[typing-only-first-party-import] - annotations are evaluated at runtime.
    CostLedgerEntryRecord,
)
from episodic.generation.draft_cost_reconciliation import (
    DraftCostSource,
    record_run_draft_costs,
)
from episodic.generation.launcher_persistence import (
    GenerationRunPersistence,
    PersistenceContext,
)
from tests.canonical_storage import (
    test_generation_run_recovery_pricing_pin as pricing_pin_race,
)
from tests.canonical_storage import (
    test_generation_run_terminal_replay_race as replay_race,
)
from tests.canonical_storage._generation_run_lease_support import (
    claim_run,
    create_runs,
)
from tests.canonical_storage._generation_run_support import (
    NOW,
    claim_run_in_independent_uow,
    make_generation_run,
)
from tests.generation_run_launcher_support import (
    draft_result,
    prepare_pending_run,
    valid_tei,
)

if typ.TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.generation.draft_script import DraftScriptResult
    from episodic.generation.launcher_support import ClaimedRun

_LATER = NOW + dt.timedelta(hours=1)
_LATER_DRAFT_AT = dt.datetime(2026, 6, 24, 13, 30, tzinfo=dt.UTC)
_CARD_EFFECTIVE = dt.datetime(2026, 6, 1, tzinfo=dt.UTC)
_CARD_RATES = {"input_tokens": 10, "output_tokens": 10}
_CHANGED_CARD_EFFECTIVE = dt.datetime(2026, 6, 20, tzinfo=dt.UTC)
_EARLIER_DRAFT_AT = dt.datetime(2026, 6, 10, 8, 30, tzinfo=dt.UTC)
_CHANGED_RATES = {"input_tokens": 20, "output_tokens": 20}
_FIRST_COST = 300  # (10 + 20) tokens at 10 minor per token.
_CHANGED_COST = 600  # (10 + 20) tokens at 20 minor per token.
_SECOND_COST = 700  # (30 + 40) tokens at 10 minor per token.
_SOURCE_COST = 300  # The draft_result fixture's (10 + 20) tokens.


def _draft_payload(
    response_id: str, *, input_tokens: int, output_tokens: int
) -> dict[str, object]:
    """Build a priceable ``draft.generated`` payload with aggregate usage."""
    return {
        "model": "gpt-4o-mini",
        "provider_name": "openai",
        "provider_operation": "chat_completions",
        "provider_response_id": response_id,
        "finish_reason": "stop",
        "content_hash": f"sha256:{response_id}",
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        },
    }


def _catalogue(tmp_path: pathlib.Path) -> pricing_pin_race.FilePricingCatalogue:
    """Write one June card and return a catalogue over it."""
    pricing_pin_race._write_card(
        tmp_path,
        filename="openai-2026-06.yaml",
        effective_from=_CARD_EFFECTIVE,
        rates=_CARD_RATES,
    )
    return pricing_pin_race._catalogue(tmp_path)


def _two_drafts() -> tuple[tuple[dict[str, object], dt.datetime], ...]:
    """Return payloads and instants for two distinct drafts."""
    return (
        (_draft_payload("resp-first", input_tokens=10, output_tokens=20), NOW),
        (_draft_payload("resp-second", input_tokens=30, output_tokens=40), _LATER),
    )


async def _seed_run(
    factory: async_sessionmaker[AsyncSession],
    *,
    events: tuple[tuple[dict[str, object], dt.datetime], ...],
    expired: bool,
) -> uuid.UUID:
    """Commit one running run, expired when asked, carrying draft events."""
    run = make_generation_run()
    await create_runs(factory, [run])
    lease_expiry = (
        NOW - dt.timedelta(minutes=1) if expired else NOW + dt.timedelta(hours=2)
    )
    await claim_run(factory, run.id, lease_expires_at=lease_expiry)
    async with SqlAlchemyUnitOfWork(factory) as uow:
        for payload, occurred_at in events:
            await uow.generation_runs.append_event(
                run.id,
                kind="draft.generated",
                payload=typ.cast("typ.Any", payload),
                occurred_at=occurred_at,
            )
        await uow.commit()
    return run.id


def _provider_costs(rows: list[CostLedgerEntryRecord]) -> list[int]:
    """Return the sorted provider-call costs in *rows*."""
    return sorted(
        row.computed_cost_minor for row in rows if row.scope == "provider_call"
    )


def _single_rollup(rows: list[CostLedgerEntryRecord]) -> CostLedgerEntryRecord:
    """Return the one task roll-up row, failing on any other count."""
    rollups = [row for row in rows if row.scope == "task"]
    assert len(rollups) == 1, rows
    return rollups[0]


def _assert_rollup_totals(
    rows: list[CostLedgerEntryRecord],
    *,
    expected_costs: list[int],
) -> None:
    """Assert the provider costs and one roll-up totalling them all."""
    assert sorted(row.scope for row in rows) == [
        *["provider_call"] * len(expected_costs),
        "task",
    ], rows
    assert _provider_costs(rows) == sorted(expected_costs), rows
    rollup = _single_rollup(rows)
    assert rollup.computed_cost_minor == sum(expected_costs), rollup
    assert rollup.recorded_at == _LATER, rollup
    assert rollup.billing_period_key == "2026-06", rollup


@pytest.mark.asyncio
async def test_reclamation_rolls_up_every_draft_once(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """A reclaimed run's roll-up totals both of its drafts."""
    factory = session_factory
    _catalogue(tmp_path)
    run_id = await _seed_run(factory, events=_two_drafts(), expired=True)

    report = await pricing_pin_race._service(factory, tmp_path).sweep()

    assert report.reclaimed == 1, report.reclaimed
    assert report.unledgered_drafts == 0, report.unledgered_drafts
    rows = await pricing_pin_race._ledger_rows(factory, run_id)
    _assert_rollup_totals(rows, expected_costs=[_FIRST_COST, _SECOND_COST])
    pins = await pricing_pin_race._pin_rows(factory, run_id)
    assert len(pins) == 1, pins


@pytest.mark.asyncio
async def test_terminal_reconciliation_rolls_up_every_draft_once(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """The terminal transaction's roll-up totals every committed draft."""
    factory = session_factory
    catalogue = _catalogue(tmp_path)
    run_id = await _seed_run(factory, events=_two_drafts(), expired=False)
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await record_run_draft_costs(uow, _recorder(uow, catalogue), run_id, None)
        await uow.commit()

    rows = await pricing_pin_race._ledger_rows(factory, run_id)
    _assert_rollup_totals(rows, expected_costs=[_FIRST_COST, _SECOND_COST])


@pytest.mark.asyncio
async def test_terminal_reconciliation_includes_the_uncommitted_source(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """An uncommitted in-memory draft joins the roll-up after committed ones."""
    factory = session_factory
    catalogue = _catalogue(tmp_path)
    run_id = await _seed_run(factory, events=_two_drafts(), expired=False)
    source = DraftCostSource(
        result=dc.replace(draft_result(valid_tei()), provider_call_usage=None),
        provider_name="openai",
        provider_operation="chat_completions",
        captured_at=_LATER,
    )
    async with SqlAlchemyUnitOfWork(factory) as uow:
        await record_run_draft_costs(uow, _recorder(uow, catalogue), run_id, source)
        await uow.commit()

    rows = await pricing_pin_race._ledger_rows(factory, run_id)
    _assert_rollup_totals(
        rows,
        expected_costs=[_FIRST_COST, _SECOND_COST, _SOURCE_COST],
    )


def _recorder(
    uow: SqlAlchemyUnitOfWork,
    catalogue: pricing_pin_race.FilePricingCatalogue,
) -> CostRecorder:
    """Build a real cost recorder over one unit of work."""
    recorder = pricing_pin_race._cost_recorder_factory(catalogue)(uow)
    assert isinstance(recorder, CostRecorder), recorder
    return recorder


def _draft_at(draft: DraftScriptResult, started_at: dt.datetime) -> DraftScriptResult:
    """Return *draft* with its provider call captured at *started_at*."""
    usage = draft.provider_call_usage
    assert usage is not None, "the draft fixture needs provider usage"
    return dc.replace(
        draft,
        provider_call_usage=dc.replace(usage, started_at=started_at),
    )


def _second_draft(first_draft: DraftScriptResult) -> DraftScriptResult:
    """Return a second draft with its own response id and later call start."""
    usage = first_draft.provider_call_usage
    assert usage is not None, "the draft fixture needs provider usage"
    return dc.replace(
        first_draft,
        provider_response_id="resp-second-draft",
        provider_call_usage=dc.replace(
            usage,
            provider_response_id="resp-second-draft",
            started_at=_LATER_DRAFT_AT,
        ),
    )


def _persistence(
    factory: async_sessionmaker[AsyncSession],
    catalogue: pricing_pin_race.FilePricingCatalogue,
) -> GenerationRunPersistence:
    """Build a persistence component wired to a real cost recorder."""
    return GenerationRunPersistence(
        runtime=PersistenceContext(
            uow_factory=lambda: SqlAlchemyUnitOfWork(factory),
            clock=lambda: NOW,
            cost_recorder_factory=pricing_pin_race._cost_recorder_factory(catalogue),
        )
    )


async def _claimed_run(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[uuid.UUID, ClaimedRun]:
    """Persist a pending run, claim it, and return its id and claimed value."""
    run_id, episode_id = await prepare_pending_run(factory)
    proof = uuid.uuid4()
    claimed = await claim_run_in_independent_uow(
        factory,
        run_id,
        ExecutionClaim(
            current_node="draft",
            started_at=NOW,
            lease_expires_at=NOW + dt.timedelta(minutes=15),
            claim_token=proof,
        ),
    )
    assert claimed is not None, "the pending run must be claimable"
    return run_id, await replay_race._claimed(factory, run_id, episode_id, proof)


@pytest.mark.asyncio
async def test_success_transaction_rolls_up_two_committed_drafts_once(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """The success terminal path totals both of its committed drafts."""
    factory = session_factory
    persistence = _persistence(factory, _catalogue(tmp_path))
    run_id, claimed_run = await _claimed_run(factory)
    first_draft = draft_result(valid_tei())
    await persistence.record_draft_generated(run_id, first_draft)
    await persistence.record_draft_generated(run_id, _second_draft(first_draft))

    await persistence.persist_success(claimed_run, first_draft)

    rows = await pricing_pin_race._ledger_rows(factory, run_id)
    assert sorted(row.scope for row in rows) == [
        "provider_call",
        "provider_call",
        "task",
    ], rows
    assert _provider_costs(rows) == [_FIRST_COST, _FIRST_COST], rows
    rollup = _single_rollup(rows)
    assert rollup.computed_cost_minor == _FIRST_COST + _FIRST_COST, rollup
    assert rollup.recorded_at == _LATER_DRAFT_AT, rollup
    assert rollup.billing_period_key == "2026-06", rollup


@pytest.mark.asyncio
async def test_two_drafts_across_a_same_month_card_change_keep_their_prices(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """Each draft's captured snapshot prices its own call despite one month pin."""
    factory = session_factory
    pricing_pin_race._write_card(
        tmp_path,
        filename="openai-2026-06-01.yaml",
        effective_from=_CARD_EFFECTIVE,
        rates={"input_tokens": 10, "output_tokens": 10},
    )
    pricing_pin_race._write_card(
        tmp_path,
        filename="openai-2026-06-24.yaml",
        effective_from=_CHANGED_CARD_EFFECTIVE,
        rates=_CHANGED_RATES,
    )
    persistence = _persistence(factory, pricing_pin_race._catalogue(tmp_path))
    run_id, claimed_run = await _claimed_run(factory)
    first_draft = _draft_at(draft_result(valid_tei()), _EARLIER_DRAFT_AT)
    second_draft = _second_draft(first_draft)
    await persistence.record_draft_generated(run_id, first_draft)
    await persistence.record_draft_generated(run_id, second_draft)

    await persistence.persist_success(claimed_run, first_draft)

    rows = await pricing_pin_race._ledger_rows(factory, run_id)
    assert sorted(row.scope for row in rows) == [
        "provider_call",
        "provider_call",
        "task",
    ], rows
    assert _provider_costs(rows) == sorted([_FIRST_COST, _CHANGED_COST]), rows
    rollup = _single_rollup(rows)
    assert rollup.computed_cost_minor == _FIRST_COST + _CHANGED_COST, rollup
    pins = await pricing_pin_race._pin_rows(factory, run_id)
    assert len(pins) == 1, pins


__all__: tuple[str, ...] = ()

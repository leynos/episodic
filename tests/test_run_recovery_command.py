"""Command-level tests for ``episodic-run-recovery``."""

import asyncio  # ruff: ignore[typing-only-standard-library-import] - annotations are evaluated at runtime.
import datetime as dt
import json
import typing as typ
import uuid  # ruff: ignore[typing-only-standard-library-import] - annotations are evaluated at runtime.

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.generation.run_recovery_report import RecoveryOutcome
from episodic.maintenance.run_recovery import main
from tests.canonical_storage._generation_run_lease_support import (
    claim_run,
    claimed_expired_run,
    create_runs,
)
from tests.canonical_storage._generation_run_support import (
    NOW,
    GenerationRunFixture,
    make_generation_run,
)
from tests.canonical_storage._postgres_claim_race_support import (
    isolated_database,
    require_dsn,
)
from tests.generation_run_recovery_service_harness import (
    RUN_A,
    ServiceHarness,
    draft_event,
    page,
)
from tests.generation_run_recovery_service_support import (
    FakeGenerationRunStore,
    RecordingCostRecorder,
    generation_run,
    observation,
)
from tests.test_run_recovery_command_support import terminate_during_held_batch

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_CANCEL_STAGES = (
    "enter",
    "fail_expired_leases",
    "list_events",
    "pin_run_pricing",
    "record_provider_call",
    "finalize_run",
    "commit",
)
_BASE_ENV: dict[str, str] = {
    "DATABASE_URL": "postgresql://unused:unused@127.0.0.1:1/unused",
    "EPISODIC_LOG_LEVEL": "ERROR",
}


def _parse_stdout(capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    """Assert standard output is exactly one JSON line and decode it."""
    captured = capsys.readouterr()
    lines = captured.out.strip().splitlines()
    assert len(lines) == 1, len(lines)
    return typ.cast("dict[str, object]", json.loads(lines[0]))


def _run(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
    *,
    environ: cabc.Mapping[str, str] | None = None,
    session_factory: object = None,
) -> tuple[int, dict[str, object]]:
    """Invoke main with captured output and decode its JSON line."""
    exit_code = main(
        argv,
        environ=_BASE_ENV if environ is None else environ,
        session_factory=typ.cast("typ.Any", session_factory),
    )
    return exit_code, _parse_stdout(capsys)


async def _seed_pending(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    created_at: dt.datetime,
) -> uuid.UUID:
    """Commit one pending run and return its id."""
    run = make_generation_run(GenerationRunFixture(created_at=created_at))
    await create_runs(session_factory, [run])
    return run.id


async def _seed_abandoned(
    session_factory: async_sessionmaker[AsyncSession],
) -> uuid.UUID:
    """Commit one claimed run whose lease already lapsed."""
    run = make_generation_run()
    await create_runs(session_factory, [run])
    await claim_run(
        session_factory,
        run.id,
        lease_expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1),
    )
    return run.id


async def _load_state(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> tuple[GenerationRunStatus, str | None, list[str]]:
    """Read the run status, category, and event kinds."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        run = await uow.generation_runs.get_run(run_id)
        events = await uow.generation_runs.list_events(run_id)
    assert run is not None, run
    return run.status, run.error_category, [event.kind for event in events]


def test_sweep_reclaims_abandoned_run_once(
    session_factory: async_sessionmaker[AsyncSession],
    _function_scoped_runner: asyncio.Runner,  # ruff: ignore[pytest-fixture-param-without-value] - pytest fixture runner.
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The sweep command fails an orphan once and a second sweep is empty."""
    run_id = _function_scoped_runner.run(_seed_abandoned(session_factory))
    exit_code, report = _run(
        ["sweep", "--batch-size", "5"],
        capsys,
        session_factory=session_factory,
    )
    assert exit_code == 0, exit_code
    assert report["outcome"] == "completed", report["outcome"]
    assert report["reclaimed"] == 1, report["reclaimed"]
    status, category, kinds = _function_scoped_runner.run(
        _load_state(session_factory, run_id)
    )
    assert status is GenerationRunStatus.FAILED, status
    assert category == "launcher.lease_expired", category
    assert kinds.count("run.failed") == 1, kinds.count("run.failed")
    exit_code, second = _run(
        ["sweep"],
        capsys,
        session_factory=session_factory,
    )
    assert exit_code == 0, exit_code
    assert second["reclaimed"] == 0, second["reclaimed"]
    _, _, kinds_after = _function_scoped_runner.run(
        _load_state(session_factory, run_id)
    )
    assert kinds_after.count("run.failed") == 1, kinds_after.count("run.failed")


def test_observe_only_command_changes_nothing(
    session_factory: async_sessionmaker[AsyncSession],
    _function_scoped_runner: asyncio.Runner,  # ruff: ignore[pytest-fixture-param-without-value] - pytest fixture runner.
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Observe-only reports the run as reclaimable without failing it."""
    run_id = _function_scoped_runner.run(_seed_abandoned(session_factory))
    exit_code, report = _run(
        ["sweep", "--observe-only"],
        capsys,
        session_factory=session_factory,
    )
    assert exit_code == 0, exit_code
    assert report["mode"] == "observe_only", report["mode"]
    assert report["reclaimable"] == 1, report["reclaimable"]
    assert report["reclaimed"] == 0, report["reclaimed"]
    status, _, _ = _function_scoped_runner.run(_load_state(session_factory, run_id))
    assert status is GenerationRunStatus.RUNNING, status


def test_refused_sweep_exits_zero_and_changes_nothing(
    session_factory: async_sessionmaker[AsyncSession],
    _function_scoped_runner: asyncio.Runner,  # ruff: ignore[pytest-fixture-param-without-value] - pytest fixture runner.
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A refusal is reported with exit 0 and leaves every run untouched."""
    first = _function_scoped_runner.run(_seed_abandoned(session_factory))
    second = _function_scoped_runner.run(_seed_abandoned(session_factory))
    exit_code, report = _run(
        ["sweep", "--max-reclaim", "1"],
        capsys,
        session_factory=session_factory,
    )
    assert exit_code == 0, exit_code
    assert report["outcome"] == "refused", report["outcome"]
    assert report["reclaimed"] == 0, report["reclaimed"]
    for run_id in (first, second):
        status, _, _ = _function_scoped_runner.run(_load_state(session_factory, run_id))
        assert status is GenerationRunStatus.RUNNING, status


def test_reclamation_error_exits_one_with_report(
    session_factory: async_sessionmaker[AsyncSession],
    _function_scoped_runner: asyncio.Runner,  # ruff: ignore[pytest-fixture-param-without-value] - pytest fixture runner.
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unpriceable draft makes the sweep report error and exit 1."""
    run = make_generation_run()
    _function_scoped_runner.run(create_runs(session_factory, [run]))
    _function_scoped_runner.run(
        claim_run(
            session_factory,
            run.id,
            lease_expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1),
        )
    )

    async def _append() -> None:
        """Append one unpriceable draft event for the claimed run."""
        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            await uow.generation_runs.append_event(
                run.id,
                kind="draft.generated",
                payload={
                    "model": "unknown-model",
                    "provider_name": "openai",
                    "provider_operation": "chat_completions",
                    "provider_response_id": "resp-1",
                    "finish_reason": "stop",
                    "content_hash": "sha256:abc",
                    "usage": {
                        "input_tokens": 1,
                        "output_tokens": 1,
                        "total_tokens": 2,
                    },
                },
                occurred_at=NOW,
            )
            await uow.commit()

    _function_scoped_runner.run(_append())
    exit_code, report = _run(["sweep"], capsys, session_factory=session_factory)
    assert exit_code == 1, exit_code
    assert report["outcome"] == "error", report["outcome"]
    status, _, _ = _function_scoped_runner.run(_load_state(session_factory, run.id))
    assert status is GenerationRunStatus.RUNNING, status


def test_fail_pending_command_fails_old_pending_run(
    session_factory: async_sessionmaker[AsyncSession],
    _function_scoped_runner: asyncio.Runner,  # ruff: ignore[pytest-fixture-param-without-value] - pytest fixture runner.
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The remedy claims and fails an old pending run with its category."""
    created = dt.datetime.now(dt.UTC) - dt.timedelta(hours=5)
    run_id = _function_scoped_runner.run(
        _seed_pending(session_factory, created_at=created)
    )
    exit_code, result = _run(
        ["fail-pending", str(run_id)],
        capsys,
        session_factory=session_factory,
    )
    assert exit_code == 0, exit_code
    assert result["run_id"] == str(run_id), result["run_id"]
    assert result["status"] == "failed", result["status"]
    assert result["error_category"] == "operator.abandoned", result["error_category"]
    status, category, kinds = _function_scoped_runner.run(
        _load_state(session_factory, run_id)
    )
    assert status is GenerationRunStatus.FAILED, status
    assert category == "operator.abandoned", category
    assert kinds == ["run.failed"], kinds


def test_fail_pending_refuses_young_and_running_runs(
    session_factory: async_sessionmaker[AsyncSession],
    _function_scoped_runner: asyncio.Runner,  # ruff: ignore[pytest-fixture-param-without-value] - pytest fixture runner.
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Refusals exit 1 with a message-free error object."""
    young = _function_scoped_runner.run(
        _seed_pending(
            session_factory,
            created_at=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1),
        )
    )
    exit_code, result = _run(
        ["fail-pending", str(young)],
        capsys,
        session_factory=session_factory,
    )
    assert exit_code == 1, exit_code
    assert result == {
        "schema": 1,
        "outcome": "error",
        "error_type": "PendingRunRefusalError",
    }, result
    running = _function_scoped_runner.run(_seed_abandoned(session_factory))
    exit_code, result = _run(
        ["fail-pending", str(running), "--minimum-age-seconds", "0"],
        capsys,
        session_factory=session_factory,
    )
    assert exit_code == 1, exit_code
    assert result["error_type"] == "PendingRunRefusalError", result["error_type"]


def test_missing_database_url_exits_two_and_names_setting(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Empty DATABASE_URL is a usage failure naming the setting."""
    exit_code = main(["sweep"], environ={"EPISODIC_LOG_LEVEL": "ERROR"})
    captured = capsys.readouterr()
    assert exit_code == 2, exit_code
    assert "DATABASE_URL" in captured.err, captured.err
    payload = json.loads(captured.out)
    assert payload == {
        "schema": 1,
        "outcome": "error",
        "error_type": "RecoverySettingsError",
    }, payload


def test_invalid_arguments_exit_two(capsys: pytest.CaptureFixture[str]) -> None:
    """Non-positive limits and malformed identifiers fail with status 2."""
    exit_code = main(
        ["sweep", "--batch-size", "0"],
        environ=_BASE_ENV,
    )
    captured = capsys.readouterr()
    assert exit_code == 2, exit_code
    assert json.loads(captured.out)["outcome"] == "error", json.loads(captured.out)[
        "outcome"
    ]
    exit_code = main(
        ["fail-pending", "not-a-uuid"],
        environ=_BASE_ENV,
    )
    captured = capsys.readouterr()
    assert exit_code == 2, exit_code
    assert json.loads(captured.out)["outcome"] == "error", json.loads(captured.out)[
        "outcome"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", _CANCEL_STAGES)
async def test_cancellation_at_each_batch_await_commits_nothing(
    stage: str,
) -> None:
    """Cancelling at any unit-of-work await leaves the run untouched."""
    run = generation_run(RUN_A)
    store = FakeGenerationRunStore(
        eligible=[run],
        runs={RUN_A: run},
        events={RUN_A: [draft_event(RUN_A)]},
        cancel_stage=stage,
    )
    harness = ServiceHarness(
        pages=[
            page(
                observation(
                    RUN_A,
                    lease_expires_at=NOW - dt.timedelta(minutes=1),
                )
            )
        ],
        store=store,
        cost_recorder=RecordingCostRecorder(cancel_stage=stage),
    )
    report = await harness.service.sweep()
    assert report.outcome is RecoveryOutcome.INTERRUPTED, report.outcome
    assert report.reclaimed == 0, report.reclaimed
    assert store.commits == 0, store.commits
    assert store.eligible == [run], store.eligible
    assert RUN_A not in store.failed_batches, store.failed_batches


@pytest.mark.asyncio
async def test_sigterm_during_held_batch_rolls_back_real_postgres() -> None:
    """SIGTERM while a batch is held open by another connection rolls back."""
    dsn = require_dsn()
    async with isolated_database(dsn) as (name, factory):
        run = await claimed_expired_run(factory)
        returncode, report, _stderr = await terminate_during_held_batch(
            dsn,
            name,
            factory,
        )
        assert returncode == 1, returncode
        assert report["outcome"] == "interrupted", report["outcome"]
        assert report["reclaimed"] == 0, report["reclaimed"]
        async with SqlAlchemyUnitOfWork(factory) as uow:
            stored = await uow.generation_runs.get_run(run.id)
            events = await uow.generation_runs.list_events(run.id)
        assert stored is not None, stored
        assert stored.status is GenerationRunStatus.RUNNING, stored.status
        assert events == (), events

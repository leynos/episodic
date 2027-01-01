"""Database seeding, stale-write, and command helpers for recovery scenarios."""

import contextlib
import datetime as dt
import io
import json
import pathlib
import typing as typ

from episodic.canonical.generation_run_errors import RunAlreadyTerminal
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.generation.launcher_persistence import (
    GenerationRunPersistence,
    PersistenceContext,
)
from episodic.generation.launcher_support import ClaimedRun, ClaimToken
from episodic.generation.run_recovery_pending import PendingRunFailer
from episodic.maintenance.run_recovery import main
from episodic.runtime_providers import utc_now
from tests.canonical_storage._generation_run_lease_support import (
    checkpoint_for,
    claim_run,
    create_runs,
)
from tests.canonical_storage._generation_run_support import (
    GenerationRunFixture,
    make_generation_run,
)
from tests.generation_run_launcher_support import (
    draft_result,
    prepare_pending_run,
    valid_tei,
)
from tests.log_record_support import preserve_logging_levels
from tests.sentry_loopback_support import sentry_server

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.domain import CanonicalEpisode, GenerationRunStatus
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from tests.steps.generation_run_recovery_support import RecoveryScenarioContext

_PRICING_DIRECTORY = (
    pathlib.Path(__file__).resolve().parents[2] / "config/pricing-snapshots"
)

#: Older than the default four-hour pending-unclaimed threshold.
OLD_PENDING_AGE = dt.timedelta(hours=5)


async def _seed_pending(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    created_at: dt.datetime,
) -> uuid.UUID:
    """Commit one pending generation run and return its identifier."""
    run = make_generation_run(GenerationRunFixture(created_at=created_at))
    await create_runs(session_factory, [run])
    return run.id


async def _seed_abandoned(
    session_factory: async_sessionmaker[AsyncSession],
) -> uuid.UUID:
    """Commit one claimed run whose lease has already expired."""
    run = make_generation_run()
    await create_runs(session_factory, [run])
    await claim_run(
        session_factory,
        run.id,
        lease_expires_at=utc_now() - dt.timedelta(minutes=1),
    )
    return run.id


def seed_pending_run(
    context: RecoveryScenarioContext,
    *,
    age: dt.timedelta,
) -> uuid.UUID:
    """Seed one pending run of the requested age."""
    run_id = context.runner.run(
        _seed_pending(
            context.session_factory,
            created_at=utc_now() - age,
        )
    )
    context.run_id = run_id
    context.run_ids.append(run_id)
    return run_id


def seed_abandoned(context: RecoveryScenarioContext) -> uuid.UUID:
    """Seed one claimed run whose lease has expired."""
    run_id = context.runner.run(_seed_abandoned(context.session_factory))
    context.run_id = run_id
    context.run_ids.append(run_id)
    return run_id


def seed_checkpointed_abandoned(
    context: RecoveryScenarioContext,
) -> uuid.UUID:
    """Seed an expired claimed run with an open review checkpoint."""
    run_id = seed_abandoned(context)

    async def _add_checkpoint() -> None:
        """Persist the open checkpoint that protects the run from reclamation."""
        async with SqlAlchemyUnitOfWork(context.session_factory) as uow:
            await uow.generation_runs.create_checkpoint(checkpoint_for(run_id))
            await uow.commit()

    context.runner.run(_add_checkpoint())
    return run_id


def seed_many_abandoned(context: RecoveryScenarioContext) -> list[uuid.UUID]:
    """Seed two expired runs and set a one-run reclaim limit."""
    run_ids = [seed_abandoned(context) for _ in range(2)]
    context.max_reclaim = 1
    return run_ids


def seed_healthy_non_terminal(context: RecoveryScenarioContext) -> None:
    """Seed three healthy pending runs and cap observation pages at two."""
    for _ in range(3):
        run_id = context.runner.run(
            _seed_pending(context.session_factory, created_at=utc_now())
        )
        context.run_ids.append(run_id)
    context.page_size = 2


def seed_newer_old_pending(context: RecoveryScenarioContext) -> uuid.UUID:
    """Seed an old pending run after the healthy runs in identifier order."""
    return seed_pending_run(context, age=OLD_PENDING_AGE)


def start_refusing_alert_provider(context: RecoveryScenarioContext) -> None:
    """Start a loopback Sentry server that refuses every request."""
    dsn, requests = context.sentry_stack.enter_context(sentry_server(status=503))
    context.alert_dsn = dsn
    context.sentry_requests = requests
    context.use_sweep_command = True


def prepare_stale_worker(context: RecoveryScenarioContext) -> None:
    """Prepare a paused worker's claim and snapshot before reclamation."""

    async def _prepare() -> None:
        """Claim the pending run with an expired lease and snapshot it."""
        run_id, episode_id = await prepare_pending_run(context.session_factory)
        await claim_run(
            context.session_factory,
            run_id,
            lease_expires_at=utc_now() - dt.timedelta(minutes=1),
        )
        async with SqlAlchemyUnitOfWork(context.session_factory) as uow:
            run = await uow.generation_runs.get_run(run_id)
            episode = await uow.episodes.get(episode_id)
            proof = await uow.generation_runs.claim_token_for(run_id)
        assert run is not None, f"run {run_id} was not persisted"
        assert episode is not None, f"episode {episode_id} was not persisted"
        context.run_id = run_id
        context.episode_id = episode_id
        context.run_ids.append(run_id)
        context.stale_claimed = ClaimedRun(
            run=run,
            episode=episode,
            sources=(),
            presenter_profiles=(),
            token=ClaimToken(run_id, proof=proof),
        )
        context.episode_before = episode

    context.runner.run(_prepare())


def reclaim_paused_worker_run(context: RecoveryScenarioContext) -> None:
    """Reclaim the paused worker's run and assert it changed state."""
    report = context.run_recovery_sweep()
    assert report.reclaimed == 1, report


def attempt_stale_completion(context: RecoveryScenarioContext) -> None:
    """Attempt the paused worker's success write after reclamation."""
    claimed = context.stale_claimed
    assert isinstance(claimed, ClaimedRun), "the stale worker claim was not prepared"
    persistence = GenerationRunPersistence(
        runtime=PersistenceContext(
            uow_factory=lambda: SqlAlchemyUnitOfWork(context.session_factory),
            clock=utc_now,
        )
    )

    async def _complete() -> None:
        """Persist the late draft and success transition."""
        await persistence.persist_success(claimed, draft_result(valid_tei()))

    try:
        context.runner.run(_complete())
    except RunAlreadyTerminal as error:
        context.stale_error = error


def fail_pending_operator(context: RecoveryScenarioContext) -> None:
    """Fail the scenario's pending run through the operator remedy."""
    run_id = context.run_id
    assert run_id is not None, "the pending run was not seeded"
    failer = PendingRunFailer(
        uow_factory=lambda: SqlAlchemyUnitOfWork(context.session_factory),
        clock=utc_now,
    )
    context.runner.run(
        failer.fail(run_id, minimum_age=OLD_PENDING_AGE),
    )


def _load_persisted[LoadedT](
    context: RecoveryScenarioContext,
    loader: cabc.Callable[[CanonicalUnitOfWork], cabc.Awaitable[LoadedT | None]],
    description: str,
) -> LoadedT:
    """Load one persisted entity through a fresh unit of work."""

    async def _load() -> LoadedT:
        """Read the entity and assert it exists."""
        async with SqlAlchemyUnitOfWork(context.session_factory) as uow:
            entity = await loader(uow)
        assert entity is not None, f"{description} was not persisted"
        return entity

    return context.runner.run(_load())


def load_run_status(
    context: RecoveryScenarioContext,
    run_id: uuid.UUID,
) -> GenerationRunStatus:
    """Return one run's persisted status."""
    return _load_persisted(
        context,
        lambda uow: uow.generation_runs.get_run(run_id),
        f"run {run_id}",
    ).status


def load_event_kinds(
    context: RecoveryScenarioContext,
    run_id: uuid.UUID,
) -> list[str]:
    """Return one run's persisted event kinds in order."""

    async def _load() -> list[str]:
        """Read the event kinds."""
        async with SqlAlchemyUnitOfWork(context.session_factory) as uow:
            events = await uow.generation_runs.list_events(run_id)
        return [event.kind for event in events]

    return context.runner.run(_load())


def load_episode_state(
    context: RecoveryScenarioContext,
    episode_id: uuid.UUID,
) -> CanonicalEpisode:
    """Return one episode's persisted state."""
    return _load_persisted(
        context,
        lambda uow: uow.episodes.get(episode_id),
        f"episode {episode_id}",
    )


def run_sweep_command(context: RecoveryScenarioContext) -> None:
    """Run the sweep command in-process against the scenario database."""
    dsn = context.alert_dsn
    assert dsn, "the refusing alert provider was not started"
    environment = {
        "DATABASE_URL": "postgresql://unused:unused@127.0.0.1:1/unused",
        "PRICING_SNAPSHOT_DIRECTORY": str(_PRICING_DIRECTORY),
        "EPISODIC_LOG_LEVEL": "ERROR",
        "EPISODIC_ALERT_PROVIDER": "sentry",
        "EPISODIC_ALERT_ENVIRONMENT": "production",
        "GENERATION_RUN_RECOVERY_SCHEDULE": "*/5 * * * *",
        "SENTRY_DSN": dsn,
    }
    stdout = io.StringIO()
    with preserve_logging_levels(), contextlib.redirect_stdout(stdout):
        exit_code = main(
            ["sweep"],
            environ=environment,
            session_factory=context.session_factory,
        )
    lines = stdout.getvalue().strip().splitlines()
    assert len(lines) == 1, lines
    context.command_exit_code = exit_code
    context.command_report = typ.cast("dict[str, object]", json.loads(lines[0]))


def finding_is_active(context: RecoveryScenarioContext, condition: str) -> bool:
    """Return whether the last published snapshot activates ``condition``."""
    snapshots = context.alert_port.published
    assert snapshots, "the sweep did not publish a finding snapshot"
    snapshot = snapshots[-1]
    for finding in snapshot.findings:
        if finding.identity.condition == condition:
            return finding.is_active
    return False

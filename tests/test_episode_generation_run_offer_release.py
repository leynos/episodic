"""Offer-release and launch-failure metrics for durable episode runs.

A cancelled or failed failure-recording step must leave the admitted run
reofferable, the launch-failure metric must carry its fixed category, and a
released run must be claimable again.
"""

import asyncio
import contextlib
import datetime as dt
import typing as typ
import uuid

import pytest

from episodic.canonical.generation_claim import ExecutionClaim
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.generation import run_scheduling
from episodic.generation.episode_run_commands import (
    EpisodeRunCommandService,
    RunOfferRegistry,
)
from episodic.generation.launcher import GenerationRunAdmissionError
from tests.fixtures.episode_regeneration import seed_regenerable_episode
from tests.fixtures.episode_regeneration_api import (
    RegenerationInstrumentation,
    expire_episode_record,
    post_episode_run,
    regeneration_client,
    run_records,
)
from tests.fixtures.generation_run_api import RecordingLauncher

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@pytest.mark.asyncio
async def test_cancelled_failure_recording_releases_the_offer(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling failure recording releases the offer for a later retry."""
    seeded = await seed_regenerable_episode(session_factory)
    entered = asyncio.Event()

    async def blocking_record(*args: object, **kwargs: object) -> None:
        """Block inside failure recording until the caller is cancelled."""
        del args, kwargs
        entered.set()
        await asyncio.Event().wait()

    launcher = RecordingLauncher()
    launcher.launch.side_effect = GenerationRunAdmissionError("capacity exhausted")
    offers = RunOfferRegistry()
    with monkeypatch.context() as patch:
        patch.setattr(run_scheduling, "record_launch_failure", blocking_record)
        async with regeneration_client(
            session_factory,
            launcher=launcher,
            instrumentation=RegenerationInstrumentation(offers=offers),
        ) as client:
            request = asyncio.create_task(post_episode_run(client, seeded.episode_id))
            try:
                await asyncio.wait_for(entered.wait(), 5)
            except BaseException:
                request.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await request
                raise
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request

    retry_launcher = RecordingLauncher()
    async with regeneration_client(
        session_factory,
        launcher=retry_launcher,
        instrumentation=RegenerationInstrumentation(offers=offers),
    ) as client:
        retry = await post_episode_run(client, seeded.episode_id)

    assert retry.status_code == 202, retry.text
    assert retry.json()["status"] == "pending", retry.json()
    assert retry_launcher.run_ids == [uuid.UUID(retry.json()["id"])], (
        retry_launcher.run_ids
    )


@pytest.mark.asyncio
async def test_failed_failure_recording_releases_the_offer(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recording failure leaves the run pending and reoffers it on retry."""
    seeded = await seed_regenerable_episode(session_factory)
    launcher = RecordingLauncher()
    launcher.launch.side_effect = [
        GenerationRunAdmissionError("capacity exhausted"),
        None,
    ]

    async def failing_record(*args: object, **kwargs: object) -> None:
        """Fail failure recording without touching the persisted run."""
        del args, kwargs
        await asyncio.sleep(0)
        msg = "the failure transaction could not commit"
        raise RuntimeError(msg)

    offers = RunOfferRegistry()
    with monkeypatch.context() as patch:
        patch.setattr(run_scheduling, "record_launch_failure", failing_record)
        async with regeneration_client(
            session_factory,
            launcher=launcher,
            instrumentation=RegenerationInstrumentation(offers=offers),
        ) as client:
            failed = await post_episode_run(client, seeded.episode_id)

    async with regeneration_client(
        session_factory,
        launcher=launcher,
        instrumentation=RegenerationInstrumentation(offers=offers),
    ) as client:
        retry = await post_episode_run(client, seeded.episode_id)

    assert failed.status_code == 500, failed.text
    assert retry.status_code == 202, retry.text
    assert retry.json()["status"] == "pending", retry.json()
    assert launcher.launch.await_count == 2, launcher.launch.await_args_list


class _MetricSpy:
    """Record bounded launch-failure counters."""

    def __init__(self) -> None:
        """Initialize an empty counter list."""
        self.counters: list[tuple[str, dict[str, str]]] = []

    def increment_counter(
        self,
        name: str,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Record one counter and its labels."""
        self.counters.append((name, dict(labels)))

    def observe_latency_ms(
        self,
        name: str,
        value: float,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Accept latency observations outside this test's scope."""
        del name, value, labels

    def observe_value(
        self,
        name: str,
        value: float,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Accept scalar observations outside this test's scope."""
        del name, value, labels


@pytest.mark.parametrize(
    ("failure", "expected_status", "category"),
    [
        pytest.param(
            GenerationRunAdmissionError("capacity exhausted"),
            503,
            "launcher.overloaded",
            id="overloaded",
        ),
        pytest.param(
            RuntimeError("task allocation failed"),
            500,
            "launcher.scheduling",
            id="scheduling",
        ),
    ],
)
@pytest.mark.asyncio
async def test_launch_failure_records_bounded_category_metric(
    session_factory: async_sessionmaker[AsyncSession],
    failure: Exception,
    expected_status: int,
    category: str,
) -> None:
    """Each launch failure increments the metric with its fixed category."""
    seeded = await seed_regenerable_episode(session_factory)
    launcher = RecordingLauncher()
    launcher.launch.side_effect = failure
    metrics = _MetricSpy()
    async with regeneration_client(
        session_factory,
        launcher=launcher,
        instrumentation=RegenerationInstrumentation(metrics=metrics),
    ) as client:
        response = await post_episode_run(client, seeded.episode_id)

    assert response.status_code == expected_status, response.text
    assert (
        "generation_launch_failure_total",
        {"category": category},
    ) in metrics.counters, metrics.counters


@pytest.mark.asyncio
async def test_run_offer_registry_claims_and_releases_a_run() -> None:
    """A fresh registry suppresses one duplicate and forgets a release."""
    registry = RunOfferRegistry()
    run_id = uuid.uuid4()

    assert await registry.claim(run_id), "the first claim must succeed"
    assert not await registry.claim(run_id), "the duplicate claim must fail"

    registry.release(run_id)

    assert await registry.claim(run_id), "a released run must be claimable again"


NOW = dt.datetime(2026, 8, 2, 9, 0, tzinfo=dt.UTC)


async def _claim_run(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> None:
    """Claim a run for execution so it leaves the pending state."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.generation_runs.claim_run_for_execution(
            run_id,
            ExecutionClaim(
                current_node="draft",
                started_at=NOW,
                lease_expires_at=NOW + dt.timedelta(minutes=5),
            ),
        )
        await uow.commit()


@pytest.mark.asyncio
async def test_registry_reports_capacity_and_sweep_order() -> None:
    """A bounded registry exposes its cap and forward sweep order."""
    registry = RunOfferRegistry(max_entries=1)
    first, second = uuid.uuid4(), uuid.uuid4()

    assert await registry.claim(first), "the first claim must succeed"
    assert not registry.over_capacity(), "one entry is within the cap"
    assert await registry.claim(second), "a distinct run must be claimable"
    assert registry.over_capacity(), "two entries must exceed a cap of one"
    assert registry.next_sweep(1) == (first,), "the sweep must start at the front"

    registry.release(first)
    assert not registry.over_capacity(), "a release must return within the cap"
    assert await registry.claim(first), "a released run must be claimable again"


@pytest.mark.asyncio
async def test_reused_running_run_releases_its_offer(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A reused run observed outside pending releases its registry entry."""
    seeded = await seed_regenerable_episode(session_factory)
    offers = RunOfferRegistry()
    async with regeneration_client(
        session_factory,
        launcher=RecordingLauncher(),
        instrumentation=RegenerationInstrumentation(offers=offers),
    ) as client:
        accepted = await post_episode_run(client, seeded.episode_id)
    run_id = uuid.UUID(accepted.json()["id"])
    await _claim_run(session_factory, run_id)
    await expire_episode_record(session_factory, key="episode-key")

    async with regeneration_client(
        session_factory,
        launcher=None,
        instrumentation=RegenerationInstrumentation(offers=offers),
    ) as client:
        retry = await post_episode_run(client, seeded.episode_id)

    assert retry.status_code == 202, retry.text
    assert retry.json()["status"] == "running", retry.json()
    assert await offers.claim(run_id), "the running run's offer must be released"


@pytest.mark.asyncio
async def test_registry_prunes_claimed_offers_when_over_capacity(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Capacity pruning releases only offers whose runs have left pending."""
    seeded = await seed_regenerable_episode(session_factory)
    offers = RunOfferRegistry(max_entries=1)
    launcher = RecordingLauncher()
    async with regeneration_client(
        session_factory,
        launcher=launcher,
        instrumentation=RegenerationInstrumentation(offers=offers),
    ) as client:
        first = await post_episode_run(client, seeded.episode_id)
    first_id = uuid.UUID(first.json()["id"])
    await _claim_run(session_factory, first_id)

    async with regeneration_client(
        session_factory,
        launcher=launcher,
        instrumentation=RegenerationInstrumentation(offers=offers),
    ) as client:
        second = await post_episode_run(
            client,
            seeded.episode_id,
            key="episode-key-2",
        )

    assert second.status_code == 202, second.text
    assert await offers.claim(first_id), "the claimed run's offer must be pruned"


@pytest.mark.asyncio
async def test_registry_sweeps_forward_past_pending_entries() -> None:
    """Repeated sweeps advance through the registry instead of rechecking a prefix."""
    registry = RunOfferRegistry(max_entries=1)
    first, second, third = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    for run_id in (first, second, third):
        assert await registry.claim(run_id), f"claim {run_id} must succeed"

    assert registry.next_sweep(2) == (first, second), "first sweep starts at the front"
    assert registry.next_sweep(2) == (third, first), (
        "the next sweep must resume after the previous batch"
    )


@pytest.mark.parametrize(
    "sweep_error",
    [
        pytest.param(RuntimeError("sweep unavailable"), id="failure"),
        pytest.param(asyncio.CancelledError(), id="cancellation"),
    ],
)
@pytest.mark.asyncio
async def test_failed_prune_releases_the_new_offer(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    sweep_error: BaseException,
) -> None:
    """A sweep that fails before launch must not retain the new offer."""
    seeded = await seed_regenerable_episode(session_factory)
    offers = RunOfferRegistry(max_entries=0)

    async def failing_prune(  # ruff: ignore[unused-async] - replaces an awaited method.
        _service: EpisodeRunCommandService,
    ) -> None:
        """Fail the capacity sweep without launching the run."""
        raise sweep_error

    monkeypatch.setattr(EpisodeRunCommandService, "_prune_offers", failing_prune)
    async with regeneration_client(
        session_factory,
        launcher=RecordingLauncher(),
        instrumentation=RegenerationInstrumentation(offers=offers),
    ) as client:
        response = None
        with contextlib.suppress(asyncio.CancelledError):
            response = await post_episode_run(client, seeded.episode_id)

    if response is not None:
        assert response.status_code >= 500, response.text
    records = await run_records(session_factory)
    run_id = records[-1].id
    assert await offers.claim(run_id), "the failed sweep must release the new offer"

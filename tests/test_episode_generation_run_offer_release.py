"""Offer-release and launch-failure metrics for durable episode runs.

A cancelled or failed failure-recording step must leave the admitted run
reofferable, the launch-failure metric must carry its fixed category, and a
released run must be claimable again.
"""

import asyncio
import typing as typ
import uuid

import pytest

from episodic.generation import run_scheduling
from episodic.generation.episode_run_commands import RunOfferRegistry
from episodic.generation.launcher import GenerationRunAdmissionError
from tests.fixtures.episode_regeneration import seed_regenerable_episode
from tests.fixtures.episode_regeneration_api import (
    RegenerationInstrumentation,
    expire_episode_record,
    post_episode_run,
    regeneration_client,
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
            await asyncio.wait_for(entered.wait(), 5)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
    await expire_episode_record(session_factory, key="episode-key")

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

"""Durable-reuse tests for episode runs after the HTTP record expires.

The tests bypass the 24-hour response replay and exercise the durable key
directly: source pinning, changed-body conflicts, type-sensitive comparison,
JSONB number normalization, and launcher re-offer behaviour.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import typing as typ
import uuid

import pytest

from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.generation_run_models import GenerationRunRecord
from episodic.generation import run_scheduling
from episodic.generation.episode_run_commands import RunOfferRegistry
from episodic.generation.launcher import GenerationRunAdmissionError
from tests.canonical_storage._generation_run_support import count_records
from tests.fixtures.episode_regeneration import (
    add_later_success,
    seed_regenerable_episode,
)
from tests.fixtures.episode_regeneration_api import (
    RegenerationInstrumentation,
    episode_payload,
    expire_episode_record,
    post_episode_run,
    regeneration_client,
)
from tests.fixtures.generation_run_api import RecordingLauncher

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

NOW = dt.datetime(2026, 8, 2, 9, 0, tzinfo=dt.UTC)


@pytest.mark.asyncio
async def test_expired_response_record_reuses_the_durable_run(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A durable retry returns the admitted pending run without reoffering it."""
    seeded = await seed_regenerable_episode(session_factory)
    launcher = RecordingLauncher()
    async with regeneration_client(session_factory, launcher=launcher) as client:
        first = await post_episode_run(client, seeded.episode_id)
        await expire_episode_record(session_factory, key="episode-key")
        retry = await post_episode_run(client, seeded.episode_id)

    run_id = uuid.UUID(first.json()["id"])
    assert retry.status_code == 202, retry.text
    assert retry.json()["id"] == str(run_id), retry.json()["id"]
    assert launcher.run_ids == [run_id], launcher.run_ids
    assert await count_records(session_factory, GenerationRunRecord) == 2, (
        "unexpected value"
    )


@pytest.mark.asyncio
async def test_expired_record_does_not_relaunch_a_running_run(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A claimed run is returned from its snapshot without another launch."""
    seeded = await seed_regenerable_episode(session_factory)
    launcher = RecordingLauncher()
    async with regeneration_client(session_factory, launcher=launcher) as client:
        first = await post_episode_run(client, seeded.episode_id)
        run_id = uuid.UUID(first.json()["id"])
        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            await uow.generation_runs.claim_run_for_execution(
                run_id,
                current_node="draft",
                started_at=NOW,
                lease_expires_at=NOW + dt.timedelta(minutes=5),
            )
            await uow.commit()
        await expire_episode_record(session_factory, key="episode-key")
        retry = await post_episode_run(client, seeded.episode_id)

    assert retry.status_code == 202, retry.text
    assert retry.json()["id"] == str(run_id), retry.json()["id"]
    assert retry.json()["status"] == "running", retry.json()["status"]
    assert launcher.run_ids == [run_id], launcher.run_ids


@pytest.mark.asyncio
async def test_expired_record_with_changed_body_conflicts_durably(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """After the HTTP record expires, durable reuse still compares meaning."""
    seeded = await seed_regenerable_episode(session_factory)
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        accepted = await post_episode_run(client, seeded.episode_id)
        await expire_episode_record(session_factory, key="episode-key")
        changed = await post_episode_run(
            client,
            seeded.episode_id,
            payload=episode_payload(skip_qa_rationale="Different meaning."),
        )

    assert accepted.status_code == 202, accepted.text
    assert changed.status_code == 409, changed.text
    assert changed.json()["code"] == "generation_run_request_conflict", (
        "unexpected value"
    )
    assert await count_records(session_factory, GenerationRunRecord) == 2, (
        "unexpected value"
    )


@pytest.mark.asyncio
async def test_expired_record_reuses_a_run_after_jsonb_number_normalization(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A JSONB-normalized number must not turn an identical retry into a conflict."""
    seeded = await seed_regenerable_episode(session_factory)
    payload = episode_payload(budget_hints={"max_tokens": 1e20})
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        accepted = await post_episode_run(
            client,
            seeded.episode_id,
            payload=payload,
        )
        await expire_episode_record(session_factory, key="episode-key")
        retry = await post_episode_run(
            client,
            seeded.episode_id,
            payload=payload,
        )

    assert accepted.status_code == 202, accepted.text
    assert retry.status_code == 202, retry.text
    assert retry.json()["id"] == accepted.json()["id"], retry.json()["id"]


@pytest.mark.asyncio
async def test_retry_keeps_the_source_pinned_by_the_first_creation(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A later successful run does not invalidate an earlier retry."""
    seeded = await seed_regenerable_episode(session_factory)
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        first = await post_episode_run(client, seeded.episode_id)
        await add_later_success(session_factory, seeded)
        await expire_episode_record(session_factory, key="episode-key")
        retry = await post_episode_run(client, seeded.episode_id)

    assert first.status_code == retry.status_code == 202, first.status_code
    assert retry.json()["id"] == first.json()["id"], retry.json()["id"]
    assert retry.json()["source_bundle_id"] == str(seeded.source_bundle_id), (
        "unexpected value"
    )


@pytest.mark.parametrize("field", ["prompt_overrides", "budget_hints"])
@pytest.mark.asyncio
async def test_durable_reuse_compares_json_meaning_type_sensitively(
    session_factory: async_sessionmaker[AsyncSession],
    field: str,
) -> None:
    """A boolean and an integer are different request meanings after expiry."""
    seeded = await seed_regenerable_episode(session_factory)
    first_payload = episode_payload(**{field: {"nested": [True]}})
    changed_payload = episode_payload(**{field: {"nested": [1]}})
    async with regeneration_client(
        session_factory, launcher=RecordingLauncher()
    ) as client:
        first = await post_episode_run(client, seeded.episode_id, payload=first_payload)
        await expire_episode_record(session_factory, key="episode-key")
        changed = await post_episode_run(
            client, seeded.episode_id, payload=changed_payload
        )

    assert first.status_code == 202, first.text
    assert changed.status_code == 409, changed.text
    assert changed.json()["code"] == "generation_run_request_conflict", changed.text
    runs = await count_records(session_factory, GenerationRunRecord)
    assert runs == 2, "only the seeded predecessor and one regeneration run exist"


@dc.dataclass(frozen=True, slots=True)
class _OfferRetryCase:
    """Whether the retry uses a second command-service instance."""

    separate_instances: bool


_OFFER_RETRY_CASES = (
    pytest.param(_OfferRetryCase(separate_instances=False), id="same-instance"),
    pytest.param(_OfferRetryCase(separate_instances=True), id="shared-registry"),
)


@pytest.mark.parametrize("case", _OFFER_RETRY_CASES)
@pytest.mark.asyncio
async def test_durable_retry_does_not_fail_an_admitted_pending_run(
    session_factory: async_sessionmaker[AsyncSession],
    case: _OfferRetryCase,
) -> None:
    """A rejected duplicate offer cannot terminalize the admitted run."""
    seeded = await seed_regenerable_episode(session_factory)
    launcher = RecordingLauncher()
    launcher.launch.side_effect = [
        None,
        GenerationRunAdmissionError("capacity exhausted"),
    ]
    offers = RunOfferRegistry()
    if case.separate_instances:
        async with regeneration_client(
            session_factory,
            launcher=launcher,
            instrumentation=RegenerationInstrumentation(offers=offers),
        ) as first_client:
            first = await post_episode_run(first_client, seeded.episode_id)
        await expire_episode_record(session_factory, key="episode-key")
        async with regeneration_client(
            session_factory,
            launcher=launcher,
            instrumentation=RegenerationInstrumentation(offers=offers),
        ) as second_client:
            retry = await post_episode_run(second_client, seeded.episode_id)
    else:
        async with regeneration_client(session_factory, launcher=launcher) as client:
            first = await post_episode_run(client, seeded.episode_id)
            await expire_episode_record(session_factory, key="episode-key")
            retry = await post_episode_run(client, seeded.episode_id)

    assert first.status_code == 202, first.text
    assert retry.status_code == 202, retry.text
    assert retry.json()["status"] == "pending", retry.json()
    assert launcher.launch.await_count == 1, launcher.launch.await_args_list


@pytest.mark.asyncio
async def test_cancelled_failure_recording_releases_the_offer(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling failure recording releases the offer for a later retry."""
    seeded = await seed_regenerable_episode(session_factory)
    entered = asyncio.Event()

    async def blocking_record(*args: object, **kwargs: object) -> None:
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

"""Integration tests for review-checkpoint submission over REST."""

import dataclasses as dc
import datetime as dt
import typing as typ
import uuid

import httpx
import pytest

from episodic.api import create_app
from episodic.canonical.domain import (
    Checkpoint,
    CheckpointResponse,
    CheckpointStatus,
    GenerationEvent,
    GenerationRunStatus,
)
from episodic.canonical.domain_enums import CheckpointAction
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from tests.canonical_storage._generation_run_support import (
    make_checkpoint,
    make_generation_run,
    persist_generation_run_prerequisites,
)
from tests.fixtures.api import build_api_dependencies
from tests.fixtures.generation_run_api import HeaderPrincipalAuthorization

if typ.TYPE_CHECKING:
    from httpx._transports.asgi import _ASGIApp
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

NOW = dt.datetime(2026, 8, 4, 9, 0, tzinfo=dt.UTC)
PRINCIPAL_A = {"Authorization": "Bearer principal-a"}
PRINCIPAL_B = {"Authorization": "Bearer principal-b"}
RUN_ACTOR = "principal-a"
_OPTIONS = ("approve", "request_changes", "edit")
_RESPONSE_FIELDS = frozenset({
    "id",
    "generation_run_id",
    "node",
    "prompt",
    "options",
    "status",
    "created_at",
    "responded_at",
    "responded_by",
    "response_action",
    "response_payload",
})


@dc.dataclass(frozen=True, slots=True)
class SeededReview:
    """A run and one review checkpoint already committed to the database."""

    run_id: uuid.UUID
    checkpoint_id: uuid.UUID


def _client(
    session_factory: async_sessionmaker[AsyncSession],
) -> httpx.AsyncClient:
    """Build an ASGI client with the header-principal authorization fake."""
    dependencies = dc.replace(
        build_api_dependencies(session_factory),
        authorization=HeaderPrincipalAuthorization(),
    )
    transport = httpx.ASGITransport(
        app=typ.cast("_ASGIApp", create_app(dependencies)),
        raise_app_exceptions=False,
    )
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


async def _seed_run(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    run_status: GenerationRunStatus = GenerationRunStatus.PENDING,
) -> uuid.UUID:
    """Persist a run owned by the test principal."""
    run = make_generation_run()
    if run_status.is_terminal():
        run = dc.replace(
            run,
            status=run_status,
            ended_at=NOW,
            started_at=NOW,
        )
    run = dc.replace(run, actor=RUN_ACTOR)
    await persist_generation_run_prerequisites(session_factory, run)
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.generation_runs.create_run(run)
        await uow.commit()
    return run.id


async def _seed_checkpoint(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
    *,
    resolve: str | None = None,
    options: tuple[str, ...] = _OPTIONS,
) -> uuid.UUID:
    """Persist a created checkpoint, optionally resolving it first."""
    checkpoint = dc.replace(make_checkpoint(run_id), options=options)
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        stored = await uow.generation_runs.create_checkpoint(checkpoint)
        match resolve:
            case "respond":
                await uow.generation_runs.respond_to_checkpoint(
                    stored.id,
                    response=CheckpointResponse(
                        action=CheckpointAction.APPROVE,
                        payload={"notes": "already decided"},
                        responded_at=NOW,
                        responded_by=RUN_ACTOR,
                    ),
                )
            case "time_out":
                await uow.generation_runs.time_out_checkpoint(stored.id, at=NOW)
            case "cancel":
                await uow.generation_runs.cancel_checkpoint(stored.id, at=NOW)
        await uow.commit()
    return stored.id


# pylint: disable-next=too-many-arguments  # Independent request fixtures.
async def _submission(
    client: httpx.AsyncClient,
    run_id: uuid.UUID,
    checkpoint_id: uuid.UUID,
    *,
    action: str = "approve",
    payload: dict[str, object] | None = None,
    headers: dict[str, str] = PRINCIPAL_A,
) -> httpx.Response:
    """Submit one checkpoint response."""
    return await client.post(
        f"/v1/generation-runs/{run_id}/checkpoint",
        headers=headers,
        json={
            "checkpoint_id": str(checkpoint_id),
            "action": action,
            "payload": {"notes": "Looks good."} if payload is None else payload,
        },
    )


async def _read_checkpoint(
    session_factory: async_sessionmaker[AsyncSession],
    checkpoint_id: uuid.UUID,
) -> Checkpoint | None:
    """Read a checkpoint through a fresh unit of work."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        return await uow.generation_runs.get_checkpoint(checkpoint_id)


async def _read_events(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: uuid.UUID,
) -> tuple[GenerationEvent, ...]:
    """Read a run's event history through a fresh unit of work."""
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        return await uow.generation_runs.list_events(run_id)


@pytest.mark.parametrize("action", ["approve", "request_changes", "edit"])
@pytest.mark.asyncio
async def test_allowed_action_commits_response_and_one_event(
    session_factory: async_sessionmaker[AsyncSession],
    action: str,
) -> None:
    """Every allowed action records the trusted responder and one event."""
    run_id = await _seed_run(session_factory)
    checkpoint_id = await _seed_checkpoint(session_factory, run_id)
    review: dict[str, object] = {
        "notes": "Reviewed.",
        "patch": {"op": "replace"},
    }
    async with _client(session_factory) as client:
        response = await _submission(
            client,
            run_id,
            checkpoint_id,
            action=action,
            payload=review,
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == str(checkpoint_id), body
    assert body["generation_run_id"] == str(run_id), body
    assert body["status"] == "responded", body
    assert body["responded_by"] == RUN_ACTOR, body
    assert body["response_action"] == action, body
    assert body["response_payload"] == review, body
    assert set(body) == _RESPONSE_FIELDS, body
    stored = await _read_checkpoint(session_factory, checkpoint_id)
    assert stored is not None, "the seeded checkpoint must exist"
    assert stored.status is CheckpointStatus.RESPONDED, stored
    events = await _read_events(session_factory, run_id)
    assert len(events) == 1, events
    assert events[0].kind == "checkpoint.responded", events[0]
    expected_event = {
        "checkpoint_id": str(checkpoint_id),
        "action": action,
        "responded_by": RUN_ACTOR,
    }
    assert events[0].payload == expected_event, events[0].payload


@pytest.mark.asyncio
async def test_action_outside_the_stored_options_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The checkpoint's options are policy, not just documentation."""
    run_id = await _seed_run(session_factory)
    checkpoint_id = await _seed_checkpoint(
        session_factory,
        run_id,
        options=("approve",),
    )
    async with _client(session_factory) as client:
        response = await _submission(
            client,
            run_id,
            checkpoint_id,
            action="request_changes",
        )

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "validation_error", response.text
    assert response.json()["details"] == {
        "field": "action",
        "constraint": "allowed_values",
    }, response.text
    stored = await _read_checkpoint(session_factory, checkpoint_id)
    assert stored is not None, "the seeded checkpoint must exist"
    assert stored.status is CheckpointStatus.CREATED, stored


@pytest.mark.parametrize("resolve", ["respond", "time_out", "cancel"])
@pytest.mark.asyncio
async def test_resolved_checkpoint_rejects_another_transition(
    session_factory: async_sessionmaker[AsyncSession],
    resolve: str,
) -> None:
    """Every terminal checkpoint state is a conflict, not an overwrite."""
    run_id = await _seed_run(session_factory)
    checkpoint_id = await _seed_checkpoint(session_factory, run_id, resolve=resolve)
    async with _client(session_factory) as client:
        response = await _submission(client, run_id, checkpoint_id)

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "checkpoint_already_terminal", response.text
    events = await _read_events(session_factory, run_id)
    assert events == (), "a rejected transition must not append an event"


@pytest.mark.asyncio
async def test_terminal_parent_rejects_a_created_checkpoint(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A terminal run cannot accept a review decision."""
    run_id = await _seed_run(
        session_factory,
        run_status=GenerationRunStatus.SUCCEEDED,
    )
    checkpoint_id = await _seed_checkpoint(session_factory, run_id)
    async with _client(session_factory) as client:
        response = await _submission(client, run_id, checkpoint_id)

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "run_already_terminal", response.text
    assert await _read_events(session_factory, run_id) == (), (
        "a rejected submission may not append an event"
    )


@pytest.mark.asyncio
async def test_missing_parent_or_checkpoint_is_concealed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An absent checkpoint and another run's checkpoint share the 404."""
    run_id = await _seed_run(session_factory)
    other_run_id = await _seed_run(session_factory)
    foreign_checkpoint = await _seed_checkpoint(session_factory, other_run_id)
    async with _client(session_factory) as client:
        missing_checkpoint = await _submission(client, run_id, uuid.uuid7())
        wrong_parent = await _submission(client, run_id, foreign_checkpoint)
        missing_run = await _submission(client, uuid.uuid7(), foreign_checkpoint)

    assert missing_checkpoint.status_code == 404, missing_checkpoint.text
    assert missing_checkpoint.json()["code"] == "checkpoint_not_found", (
        missing_checkpoint.text
    )
    assert wrong_parent.status_code == 404, wrong_parent.text
    assert wrong_parent.json()["code"] == "checkpoint_not_found", wrong_parent.text
    assert missing_run.status_code == 404, missing_run.text
    assert missing_run.json()["code"] == "generation_run_not_found", missing_run.text
    assert await _read_events(session_factory, run_id) == (), (
        "a refused submission may not append an event"
    )
    assert await _read_events(session_factory, other_run_id) == (), (
        "a refused submission may not append an event"
    )


@pytest.mark.asyncio
async def test_foreign_principal_cannot_submit(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The parent run's owner is the only permitted responder."""
    run_id = await _seed_run(session_factory)
    checkpoint_id = await _seed_checkpoint(session_factory, run_id)
    async with _client(session_factory) as client:
        response = await _submission(
            client,
            run_id,
            checkpoint_id,
            headers=PRINCIPAL_B,
        )

    assert response.status_code == 404, response.text
    assert response.json()["code"] == "generation_run_not_found", response.text
    stored = await _read_checkpoint(session_factory, checkpoint_id)
    assert stored is not None, "the seeded checkpoint must exist"
    assert stored.status is CheckpointStatus.CREATED, stored


@pytest.mark.parametrize(
    "body",
    [
        {"action": "approve", "payload": {}},
        {"checkpoint_id": "not-a-uuid", "action": "approve", "payload": {}},
        {"checkpoint_id": "018f0c2a-0000-7000-8000-000000000001", "payload": {}},
        {
            "checkpoint_id": "018f0c2a-0000-7000-8000-000000000001",
            "action": "reject",
            "payload": {},
        },
        {
            "checkpoint_id": "018f0c2a-0000-7000-8000-000000000001",
            "action": "approve",
            "payload": [],
        },
    ],
)
@pytest.mark.asyncio
async def test_malformed_submissions_are_rejected(
    session_factory: async_sessionmaker[AsyncSession],
    body: dict[str, object],
) -> None:
    """Required fields, enum membership, payload shape, and unknowns are checked."""
    run_id = await _seed_run(session_factory)
    async with _client(session_factory) as client:
        response = await client.post(
            f"/v1/generation-runs/{run_id}/checkpoint",
            headers=PRINCIPAL_A,
            json=body,
        )

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "validation_error", response.text


@pytest.mark.asyncio
async def test_repeated_submission_keeps_the_first_response(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A second successful decision is a conflict and changes nothing."""
    run_id = await _seed_run(session_factory)
    checkpoint_id = await _seed_checkpoint(session_factory, run_id)
    async with _client(session_factory) as client:
        first = await _submission(
            client,
            run_id,
            checkpoint_id,
            payload={"notes": "First decision."},
        )
        second = await _submission(
            client,
            run_id,
            checkpoint_id,
            payload={"notes": "Second decision."},
        )

    assert first.status_code == 200, first.text
    assert second.status_code == 409, second.text
    assert second.json()["code"] == "checkpoint_already_terminal", second.text
    stored = await _read_checkpoint(session_factory, checkpoint_id)
    assert stored is not None, "the seeded checkpoint must exist"
    assert stored.response_payload == {"notes": "First decision."}, (
        stored.response_payload
    )
    assert len(await _read_events(session_factory, run_id)) == 1, (
        "exactly one response event must be durable"
    )

"""Behavioural coverage for observing and reviewing generation runs.

The scenarios poll a run, read its event stream, and submit review decisions
over REST, asserting the observable state transitions and error envelopes.
"""

import asyncio
import dataclasses as dc
import typing as typ

import httpx
import pytest
from pytest_bdd import given, scenario, then, when

from episodic.api import create_app
from episodic.canonical.domain import (
    Checkpoint,
    CheckpointStatus,
    GenerationEvent,
    GenerationRunStatus,
)
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.canonical.storage.review_checkpoints import (
    SqlAlchemyReviewCheckpointStore,
)
from tests.canonical_storage._generation_run_support import (
    make_checkpoint,
    make_generation_run,
    persist_generation_run_prerequisites,
)
from tests.fixtures.api import build_api_dependencies
from tests.fixtures.generation_run_api import HeaderPrincipalAuthorization

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.canonical.domain import CanonicalEpisode

_FEATURE = "../features/generation_run_rest.feature"
_OWNER = {"Authorization": "Bearer principal-a"}
_OTHER = {"Authorization": "Bearer principal-b"}
_ACTOR = "principal-a"


@dc.dataclass(slots=True)
class RestContext:
    """Scenario state for the generation-run review feature."""

    session_factory: async_sessionmaker[AsyncSession]
    runner: asyncio.Runner
    responses: list[httpx.Response] = dc.field(default_factory=list)
    episode_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None
    checkpoint_id: uuid.UUID | None = None
    other_run_id: uuid.UUID | None = None
    other_checkpoint_id: uuid.UUID | None = None

    async def request(
        self,
        method: str,
        path: str,
        *,
        headers: cabc.Mapping[str, str] = _OWNER,
        json: object | None = None,
    ) -> httpx.Response:
        """Issue one request against the in-process Falcon application."""
        dependencies = dc.replace(
            build_api_dependencies(self.session_factory),
            authorization=HeaderPrincipalAuthorization(),
        )
        transport = httpx.ASGITransport(
            app=typ.cast("typ.Any", create_app(dependencies)),
            raise_app_exceptions=False,
        )
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            return await client.request(method, path, headers=dict(headers), json=json)

    def send(
        self,
        method: str,
        path: str,
        *,
        headers: cabc.Mapping[str, str] = _OWNER,
        json: object | None = None,
    ) -> httpx.Response:
        """Issue one request and retain it as scenario evidence."""
        response = self.runner.run(
            self.request(method, path, headers=headers, json=json)
        )
        self.responses.append(response)
        return response


@pytest.fixture
def context(
    session_factory: async_sessionmaker[AsyncSession],
    _function_scoped_runner: asyncio.Runner,
) -> RestContext:
    """Provide scenario state for one review feature example."""
    return RestContext(session_factory, _function_scoped_runner)


@scenario(_FEATURE, "Observe an initial run before any draft succeeds")
def test_observe_initial_pending_run() -> None:
    """Run the early-run visibility scenario."""


@scenario(_FEATURE, "Record an allowed review decision")
def test_record_allowed_review_decision() -> None:
    """Run the accepted review scenario."""


@scenario(_FEATURE, "Refuse a checkpoint from another run")
def test_refuse_checkpoint_from_another_run() -> None:
    """Run the mismatched-parent scenario."""


@scenario(_FEATURE, "Roll back an incomplete review decision")
def test_rollback_incomplete_review_decision() -> None:
    """Run the rollback scenario."""


def _required(value: uuid.UUID | None, label: str) -> uuid.UUID:
    """Return a scenario identifier that must have been seeded."""
    assert value is not None, label
    return value


def _seed_run(
    context: RestContext,
    *,
    status: GenerationRunStatus = GenerationRunStatus.PENDING,
) -> uuid.UUID:
    """Persist an actor-owned run without a successful-run pointer."""
    run = dc.replace(make_generation_run(), actor=_ACTOR, status=status)
    context.runner.run(
        persist_generation_run_prerequisites(context.session_factory, run)
    )

    async def _persist() -> None:
        """Commit the seeded run."""
        async with SqlAlchemyUnitOfWork(context.session_factory) as uow:
            await uow.generation_runs.create_run(run)
            await uow.commit()

    context.runner.run(_persist())
    return run.id


def _seed_checkpoint(context: RestContext, run_id: uuid.UUID) -> uuid.UUID:
    """Persist a created checkpoint on the run."""
    checkpoint = make_checkpoint(run_id)

    async def _persist() -> None:
        """Commit the seeded checkpoint."""
        async with SqlAlchemyUnitOfWork(context.session_factory) as uow:
            await uow.generation_runs.create_checkpoint(checkpoint)
            await uow.commit()

    context.runner.run(_persist())
    return checkpoint.id


async def _checkpoint(
    context: RestContext, checkpoint_id: uuid.UUID
) -> Checkpoint | None:
    """Read a checkpoint through a fresh unit of work."""
    async with SqlAlchemyUnitOfWork(context.session_factory) as uow:
        return await uow.generation_runs.get_checkpoint(checkpoint_id)


async def _events(
    context: RestContext, run_id: uuid.UUID
) -> tuple[GenerationEvent, ...]:
    """Read a run's events through a fresh unit of work."""
    async with SqlAlchemyUnitOfWork(context.session_factory) as uow:
        return await uow.generation_runs.list_events(run_id)


def _submit(context: RestContext) -> httpx.Response:
    """Submit the scenario's checkpoint with review notes."""
    return context.send(
        "POST",
        f"/v1/generation-runs/{context.run_id}/checkpoint",
        json={
            "checkpoint_id": str(context.checkpoint_id),
            "action": "approve",
            "payload": {"notes": "Approved after review."},
        },
    )


@given("an owned episode has a pending first generation run")
def pending_first_run(context: RestContext) -> None:
    """Persist an actor-owned pending run for an episode."""
    context.run_id = _seed_run(context)
    context.episode_id = context.runner.run(_episode_of(context, context.run_id))


async def _episode_of(context: RestContext, run_id: uuid.UUID) -> uuid.UUID:
    """Return the episode a run belongs to."""
    async with SqlAlchemyUnitOfWork(context.session_factory) as uow:
        run = await uow.generation_runs.get_run(run_id)
        assert run is not None, "the seeded run must exist"
        return run.episode_id


@given("the episode has no successful generation pointer")
def no_success_pointer(context: RestContext) -> None:
    """Assert the episode has no last-successful-run pointer."""

    async def _load() -> CanonicalEpisode | None:
        """Load the scenario's episode."""
        async with SqlAlchemyUnitOfWork(context.session_factory) as uow:
            return await uow.episodes.get(_required(context.episode_id, "episode"))

    episode = context.runner.run(_load())
    assert episode is not None, "the seeded episode must exist"
    assert episode.last_generation_run_id is None, episode


@when("the owner lists the episode generation runs")
def owner_lists_runs(context: RestContext) -> None:
    """List the episode's runs as the owning principal."""
    context.send("GET", f"/v1/episodes/{context.episode_id}/generation-runs")


@then("the response is 200 and includes the pending run")
def response_includes_pending_run(context: RestContext) -> None:
    """Assert the pending run is visible before any draft persisted."""
    response = context.responses[-1]
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["id"] for item in items] == [str(context.run_id)], items
    assert response.json()["total"] == 1, response.json()


@then("another principal cannot observe that run or its count")
def another_principal_is_concealed(context: RestContext) -> None:
    """Assert another principal receives the shared 404."""
    response = context.send(
        "GET",
        f"/v1/episodes/{context.episode_id}/generation-runs",
        headers=_OTHER,
    )
    assert response.status_code == 404, response.text


@given("an owned non-terminal run has a created review checkpoint")
def owned_run_with_checkpoint(context: RestContext) -> None:
    """Persist a created checkpoint on an actor-owned run."""
    context.run_id = _seed_run(context)
    context.checkpoint_id = _seed_checkpoint(context, context.run_id)


@given("approve is an allowed checkpoint option")
def approve_is_allowed(context: RestContext) -> None:
    """Assert the stored checkpoint permits approval."""
    checkpoint = context.runner.run(
        _checkpoint(context, _required(context.checkpoint_id, "checkpoint"))
    )
    assert checkpoint is not None, "the checkpoint must exist"
    assert "approve" in checkpoint.options, checkpoint.options


@when("the owner submits approve with review notes")
def submit_approve(context: RestContext) -> None:
    """Submit the approval decision."""
    _submit(context)


@then("the response is 200 with the trusted responder and responded status")
def response_shows_trusted_responder(context: RestContext) -> None:
    """Assert the response uses the authenticated principal and resolved state."""
    response = context.responses[-1]
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "responded", body
    assert body["responded_by"] == _ACTOR, body
    assert body["response_action"] == "approve", body
    assert body["response_payload"] == {"notes": "Approved after review."}, body


@then("exactly one checkpoint.responded event is durable")
def exactly_one_event(context: RestContext) -> None:
    """Assert one response event exists for the run."""
    events = context.runner.run(_events(context, _required(context.run_id, "run")))
    kinds = [event.kind for event in events]
    assert kinds == ["checkpoint.responded"], kinds


@then("submitting the checkpoint again returns 409")
def second_submission_conflicts(context: RestContext) -> None:
    """Assert a repeated decision is a conflict, not an overwrite."""
    response = _submit(context)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "checkpoint_already_terminal", response.text


@given("two owned runs have distinct review checkpoints")
def two_runs_with_checkpoints(context: RestContext) -> None:
    """Persist two actor-owned runs, each with its own checkpoint."""
    context.run_id = _seed_run(context)
    context.checkpoint_id = _seed_checkpoint(context, context.run_id)
    context.other_run_id = _seed_run(context)
    context.other_checkpoint_id = _seed_checkpoint(context, context.other_run_id)


@when("a checkpoint is submitted through the other run URL")
def submit_through_wrong_run(context: RestContext) -> None:
    """Submit the first checkpoint under the second run's URL."""
    response = context.send(
        "POST",
        f"/v1/generation-runs/{context.other_run_id}/checkpoint",
        json={
            "checkpoint_id": str(context.checkpoint_id),
            "action": "approve",
            "payload": {"notes": "Wrong parent."},
        },
    )
    assert response.status_code == 404, response.text


@then("the response is 404 and neither checkpoint nor event history changes")
def mismatched_parent_changes_nothing(context: RestContext) -> None:
    """Assert the refusal concealed the child and wrote nothing."""
    response = context.responses[-1]
    assert response.json()["code"] == "checkpoint_not_found", response.text
    checkpoint = context.runner.run(
        _checkpoint(context, _required(context.checkpoint_id, "checkpoint"))
    )
    assert checkpoint is not None, "the checkpoint must survive"
    assert checkpoint.status is CheckpointStatus.CREATED, checkpoint
    assert (
        context.runner.run(_events(context, _required(context.run_id, "run"))) == ()
    ), "no response event may be durable"
    assert (
        context.runner.run(
            _events(context, _required(context.other_run_id, "other run"))
        )
        == ()
    ), "the other run may not gain an event"


@when("persistence fails after staging its response event")
def persistence_fails(
    context: RestContext,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail the checkpoint transition after the event has been staged."""

    async def _fail(*args: object, **kwargs: object) -> Checkpoint:
        """Fail the transition after its response event was staged."""
        await asyncio.sleep(0)
        message = "injected transition failure"
        raise RuntimeError(message)

    monkeypatch.setattr(
        SqlAlchemyReviewCheckpointStore,
        "respond_to_checkpoint",
        _fail,
    )
    response = _submit(context)
    assert response.status_code == 500, response.text


@then("a fresh read finds the checkpoint still created")
def checkpoint_still_created(context: RestContext) -> None:
    """Assert the rolled-back transition left the checkpoint untouched."""
    checkpoint = context.runner.run(
        _checkpoint(context, _required(context.checkpoint_id, "checkpoint"))
    )
    assert checkpoint is not None, "the checkpoint must survive"
    assert checkpoint.status is CheckpointStatus.CREATED, checkpoint


@then("no checkpoint.responded event is durable")
def no_response_event(context: RestContext) -> None:
    """Assert the staged event was rolled back with the response."""
    events = context.runner.run(_events(context, _required(context.run_id, "run")))
    assert [event.kind for event in events] == [], events

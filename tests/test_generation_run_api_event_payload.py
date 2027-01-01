"""API tests for event payload filtering on the generation-run event route."""

import dataclasses as dc
import datetime as dt
import typing as typ

import httpx
import pytest

from episodic.api import create_app
from episodic.cost.pricing_snapshot_payload import pricing_snapshot_payload
from tests.fixtures.api import build_api_dependencies
from tests.fixtures.cost import v1_pricing_snapshot
from tests.fixtures.generation_run_api import (
    HeaderPrincipalAuthorization,
    RecordingLauncher,
    create_ready_ingestion_job,
    generation_payload,
)

if typ.TYPE_CHECKING:
    import uuid

    from httpx._transports.asgi import _ASGIApp
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.api.types import UowFactory

_EVENT_INSTANT = dt.datetime(2026, 12, 29, 12, 0, tzinfo=dt.UTC)


def _draft_event_payload() -> dict[str, object]:
    """Build a draft payload carrying the durable recovery snapshot."""
    return {
        "model": "gpt-4o-mini",
        "provider_name": "openai",
        "provider_operation": "chat_completions",
        "provider_response_id": "resp-draft-1",
        "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
        "pricing_snapshot": pricing_snapshot_payload(v1_pricing_snapshot()),
    }


async def _append_draft_event(
    uow_factory: UowFactory,
    run_id: uuid.UUID,
) -> None:
    """Persist one draft event carrying an embedded pricing snapshot."""
    async with uow_factory() as uow:
        await uow.generation_runs.append_event(
            run_id,
            kind="draft.generated",
            payload=_draft_event_payload(),
            occurred_at=_EVENT_INSTANT,
        )
        await uow.commit()


async def _stored_draft_payload(uow_factory: UowFactory, run_id: uuid.UUID) -> object:
    """Read back the durable draft event payload from storage."""
    async with uow_factory() as uow:
        events = await uow.generation_runs.list_events(run_id)
    draft_events = [event for event in events if event.kind == "draft.generated"]
    assert len(draft_events) == 1, events
    return draft_events[0].payload.get("pricing_snapshot")


async def _create_generation_run(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    launcher: RecordingLauncher,
) -> uuid.UUID:
    """Create one generation run through the API and return its identifier."""
    ingestion_job_id = await create_ready_ingestion_job(client, headers)
    created = await client.post(
        f"/v1/ingestion-jobs/{ingestion_job_id}/generation-runs",
        headers={**headers, "Idempotency-Key": "generation-key"},
        json=generation_payload(),
    )
    assert created.status_code == 202, created.text
    return launcher.run_ids[0]


def _assert_filtered_event(response: httpx.Response) -> None:
    """Assert the wire payload keeps draft facts and drops the snapshot."""
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["kind"] for item in items] == ["draft.generated"], items
    payload = items[0]["payload"]
    assert payload == {
        "model": "gpt-4o-mini",
        "provider_name": "openai",
        "provider_operation": "chat_completions",
        "provider_response_id": "resp-draft-1",
        "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
    }, payload


@pytest.mark.asyncio
async def test_generation_events_omit_embedded_pricing_snapshot(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The event route hides the recovery snapshot while storage keeps it."""
    launcher = RecordingLauncher()
    dependencies = dc.replace(
        build_api_dependencies(session_factory),
        authorization=HeaderPrincipalAuthorization(),
        launcher=launcher,
    )
    headers = {"Authorization": "Bearer principal-a"}
    transport = httpx.ASGITransport(app=typ.cast("_ASGIApp", create_app(dependencies)))
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        run_id = await _create_generation_run(client, headers, launcher)
        await _append_draft_event(dependencies.uow_factory, run_id)
        events_response = await client.get(
            f"/v1/generation-runs/{run_id}/events",
            headers=headers,
        )

    _assert_filtered_event(events_response)
    stored = await _stored_draft_payload(dependencies.uow_factory, run_id)
    assert stored == pricing_snapshot_payload(v1_pricing_snapshot()), stored

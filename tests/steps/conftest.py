"""Shared step definitions for the no-QA generation behavioural features.

pytest-bdd registers each step as a fixture in the module that declares it, so
steps shared by more than one scenario module belong in this conftest rather
than in either module.
"""

import asyncio  # ruff: ignore[typing-only-standard-library-import] - pytest resolves fixture annotations at runtime.
import typing as typ
from pathlib import Path  # ruff: ignore[typing-only-standard-library-import] - pytest resolves step annotations at runtime.

import pytest
from pytest_bdd import given

from tests.steps.no_qa_generation_slice_support import (
    NoQaGenerationSliceContext,
    configure_vidaimock,
    create_ingestion_job_with_source,
    enable_provider_failure,
    require,
    select_malformed_completion,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@pytest.fixture
def context(
    session_factory: async_sessionmaker[AsyncSession],
    _function_scoped_runner: asyncio.Runner,
) -> cabc.Iterator[NoQaGenerationSliceContext]:
    """Provide shared scenario state and release external resources after."""
    ctx = NoQaGenerationSliceContext(session_factory, _function_scoped_runner)
    yield ctx
    ctx.tear_down()


@given("a Vidai Mock inference server is running")
def vidai_mock_server_running(
    context: NoQaGenerationSliceContext, tmp_path: Path
) -> None:
    """Start Vidai Mock and wire the complete application stack."""
    configure_vidaimock(context, tmp_path)


@given("a series profile exists")
def series_profile_exists(context: NoQaGenerationSliceContext) -> None:
    """Create the series profile used by the ingestion job."""
    response = context.runner.run(
        context.request(
            "POST",
            "/v1/series-profiles",
            json={
                "slug": "no-qa-bdd",
                "title": "No-QA BDD",
                "description": "BDD fixture.",
                "configuration": {},
                "actor": "editor@example.com",
            },
        )
    )
    assert response.status_code == 201, response.text
    context.profile_id = response.json()["id"]


@given("a host presenter profile and a guest presenter profile are bound")
def presenter_profiles_are_bound(context: NoQaGenerationSliceContext) -> None:
    """Create and bind host and guest profile revisions to the series."""
    profile_id = require(context.profile_id, "series profile")
    for kind, name in (("host_profile", "BDD Host"), ("guest_profile", "BDD Guest")):
        document = context.runner.run(
            context.request(
                "POST",
                f"/v1/series-profiles/{profile_id}/reference-documents",
                json={
                    "kind": kind,
                    "lifecycle_state": "active",
                    "metadata": {"name": name},
                },
            )
        )
        assert document.status_code == 201, document.text
        document_id = document.json()["id"]
        revision = context.runner.run(
            context.request(
                "POST",
                f"/v1/series-profiles/{profile_id}/reference-documents/"
                f"{document_id}/revisions",
                json={
                    "content": {"summary": f"{name} profile content."},
                    "content_hash": f"no-qa-{kind}",
                    "author": "editor@example.com",
                    "change_note": "Create BDD presenter.",
                },
            )
        )
        assert revision.status_code == 201, revision.text
        binding = context.runner.run(
            context.request(
                "POST",
                "/v1/reference-bindings",
                json={
                    "reference_document_revision_id": revision.json()["id"],
                    "target_kind": "series_profile",
                    "series_profile_id": profile_id,
                },
            )
        )
        assert binding.status_code == 201, binding.text


@given("an ingestion job with an attached source document")
def ingestion_job_has_source(context: NoQaGenerationSliceContext) -> None:
    """Create a ready ingestion job with deterministic source content."""
    create_ingestion_job_with_source(context)


@given("the inference server is configured to fail")
def inference_server_fails(context: NoQaGenerationSliceContext) -> None:
    """Enable deterministic provider failure injection."""
    enable_provider_failure(context)


@given("the inference server is configured to return a non-TEI completion")
def inference_server_returns_non_tei(context: NoQaGenerationSliceContext) -> None:
    """Select a completion that cannot form a TEI draft."""
    select_malformed_completion(context)

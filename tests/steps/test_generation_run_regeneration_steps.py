"""Behavioural coverage for episode regeneration through the REST API.

The scenarios drive a seeded episode through acceptance, replay, and conflict
paths, asserting the durable run and launcher behaviour rather than HTTP shapes
alone.
"""

import typing as typ

from pytest_bdd import given, scenario, then, when

from tests.steps.no_qa_generation_slice_support import (
    NoQaGenerationSliceContext,
    create_ingestion_job_with_source,
    enable_provider_failure,
    generation_payload,
    post_no_qa_run,
    require,
)

_FEATURE = "../features/no_qa_generation_slice.feature"
_TEMPLATE_ID = "018f0c2a-0000-7000-8000-000000000001"
_MARKER = b"_episodic_generation_scope"


@scenario(_FEATURE, "Regenerate an existing episode once per request")
def test_regenerate_episode_once_per_request() -> None:
    """Run the idempotent regeneration scenario."""


@scenario(_FEATURE, "Report inference failure during regeneration")
def test_regeneration_reports_provider_failure() -> None:
    """Run the regeneration failure scenario."""


def _regeneration_payload() -> dict[str, object]:
    """Return a valid episode regeneration request body."""
    return {
        "quality_mode": "draft_without_qa",
        "skip_qa_rationale": "Regenerate the existing episode.",
        "template_id": _TEMPLATE_ID,
        "prompt_overrides": {"tone": "warm"},
        "budget_hints": {"max_tokens": 900},
    }


def _regenerate(context: NoQaGenerationSliceContext, key: str) -> None:
    """Post one regeneration request and drain the launcher."""
    episode_id = require(context.episode_id, "episode")
    response = context.runner.run(
        context.request(
            "POST",
            f"/v1/episodes/{episode_id}/generation-runs",
            headers={"Idempotency-Key": key},
            json=_regeneration_payload(),
        )
    )
    context.regeneration_responses.append(response)
    launcher = require(context.launcher, "generation launcher")
    context.runner.run(launcher.drain())


def _tei_version(context: NoQaGenerationSliceContext) -> int:
    """Return the episode's current durable TEI revision."""
    episode_id = require(context.episode_id, "episode")
    response = context.runner.run(
        context.request("GET", f"/v1/episodes/{episode_id}/tei")
    )
    assert response.status_code == 200, response.text
    return typ.cast("int", response.json()["version"])


def _initial_run(context: NoQaGenerationSliceContext) -> None:
    """Create the episode's initial successful generation through ingestion."""
    create_ingestion_job_with_source(context)
    post_no_qa_run(context, generation_payload())
    response = context.responses[0]
    assert response.status_code == 202, response.text
    context.episode_id = response.json()["episode_id"]
    context.initial_run_id = response.json()["id"]
    context.initial_tei_version = _tei_version(context)


@given("Vidai Mock returns a valid draft for an owned completed episode")
def valid_draft_for_completed_episode(
    context: NoQaGenerationSliceContext,
) -> None:
    """Persist a completed episode with one successful generation run."""
    _initial_run(context)


@given("Vidai Mock returns a deterministic provider failure")
def deterministic_provider_failure(context: NoQaGenerationSliceContext) -> None:
    """Prepare a completed episode, then fail every further provider call."""
    _initial_run(context)
    enable_provider_failure(context)


@when("the owner creates an episode generation run with a fresh key")
def create_regeneration_run(context: NoQaGenerationSliceContext) -> None:
    """Create one episode-scoped regeneration run."""
    _regenerate(context, "episode-regeneration")


@when("repeats the same request with the same key")
def repeat_regeneration_run(context: NoQaGenerationSliceContext) -> None:
    """Submit the identical regeneration request again."""
    _regenerate(context, "episode-regeneration")


@when("the owner regenerates an eligible episode")
def regenerate_eligible_episode(context: NoQaGenerationSliceContext) -> None:
    """Start a regeneration whose provider will fail."""
    _regenerate(context, "episode-regeneration-failure")


@then("both responses identify the same new run on the existing episode")
def both_responses_identify_one_run(context: NoQaGenerationSliceContext) -> None:
    """Replay and creation name the same run, distinct from the first run."""
    first, replay = context.regeneration_responses
    assert first.status_code == replay.status_code == 202, (
        first.text,
        replay.text,
    )
    body = first.json()
    assert replay.json()["id"] == body["id"], (body, replay.json())
    assert body["episode_id"] == context.episode_id, body
    assert body["id"] != context.initial_run_id, body


@then("only one new inference request is made")
def one_new_inference_request(context: NoQaGenerationSliceContext) -> None:
    """Assert the replay launches nothing and no marker reaches the provider."""
    assert context.inference_requests == 2, context.inference_requests
    assert all(_MARKER not in body for body in context.inference_bodies), (
        "the server-owned scope marker must not reach provider prompts"
    )


@then("polling reaches succeeded with a new durable TEI revision")
def polling_reaches_new_revision(context: NoQaGenerationSliceContext) -> None:
    """Assert the regenerated draft advanced the episode revision."""
    location = context.regeneration_responses[0].headers["Location"]
    response = context.runner.run(context.request("GET", location))
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "succeeded", response.json()
    initial = require(context.initial_tei_version, "initial TEI revision")
    assert _tei_version(context) > initial, "regeneration must persist a revision"


@then("polling reaches failed with the existing stable failure category")
def polling_reaches_stable_failure(context: NoQaGenerationSliceContext) -> None:
    """Assert a provider failure keeps the established classification."""
    location = context.regeneration_responses[0].headers["Location"]
    response = context.runner.run(context.request("GET", location))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "failed", body
    assert body["error_category"] == "provider.transient", body


@then("the previous successful episode revision remains available")
def previous_revision_remains(context: NoQaGenerationSliceContext) -> None:
    """Assert a failed regeneration leaves the last successful TEI untouched."""
    assert _tei_version(context) == context.initial_tei_version, (
        "a failed regeneration must not advance the episode revision"
    )

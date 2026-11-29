"""Behavioural coverage for the no-QA source-to-script REST slice."""

from pytest_bdd import parsers, scenario, then, when

from episodic.canonical.tei import parse_tei_header
from tests.steps import no_qa_generation_slice_assertions
from tests.steps.no_qa_generation_slice_support import (
    NoQaGenerationSliceContext,
    assert_replay_headers,
    assert_response_status,
    assert_tei_response,
    generation_payload,
    post_no_qa_run,
    require,
)

_FEATURE = "../features/no_qa_generation_slice.feature"


@scenario(_FEATURE, "Draft generation without QA produces a downloadable TEI-P5 script")
def test_no_qa_generation_produces_downloadable_tei() -> None:
    """Run the no-QA generation happy path."""


@scenario(_FEATURE, "Reusing an idempotency key with the same body replays the run")
def test_no_qa_generation_idempotency_replays_same_body() -> None:
    """Run the idempotent replay scenario."""


@scenario(_FEATURE, "Reusing an idempotency key with a different body conflicts")
def test_no_qa_generation_idempotency_conflicts_on_body_mismatch() -> None:
    """Run the idempotency conflict scenario."""


@scenario(_FEATURE, "A missing rationale is rejected")
def test_no_qa_generation_rejects_missing_rationale() -> None:
    """Run the missing-rationale scenario."""


@scenario(_FEATURE, "An unsupported quality mode is unprocessable")
def test_no_qa_generation_rejects_unsupported_quality_mode() -> None:
    """Run the unsupported-quality-mode scenario."""


@scenario(_FEATURE, "Generation failure is reported on the run")
def test_no_qa_generation_reports_generation_failure() -> None:
    """Run the provider failure scenario."""


@scenario(_FEATURE, "A malformed completion is reported as a failed run")
def test_no_qa_generation_reports_malformed_completion() -> None:
    """Run the malformed-completion scenario."""


@when("I create a draft-without-qa generation run for the ingested episode")
def create_draft_without_qa_run(context: NoQaGenerationSliceContext) -> None:
    """Create one no-QA generation run."""
    post_no_qa_run(context, generation_payload())


@when("I create a draft-without-qa run twice with the same idempotency key and body")
def create_draft_without_qa_run_twice(context: NoQaGenerationSliceContext) -> None:
    """Replay an identical generation request."""
    post_no_qa_run(context, generation_payload())
    post_no_qa_run(context, generation_payload())


@when("I create a draft-without-qa run, then reuse the key with a different rationale")
def create_draft_without_qa_run_with_changed_body(
    context: NoQaGenerationSliceContext,
) -> None:
    """Reuse an idempotency key with changed input."""
    post_no_qa_run(context, generation_payload())
    post_no_qa_run(context, generation_payload(skip_qa_rationale="Changed rationale."))


@when("I create a draft-without-qa run without a skip_qa_rationale")
def create_draft_without_qa_run_without_rationale(
    context: NoQaGenerationSliceContext,
) -> None:
    """Submit a request without its required rationale."""
    post_no_qa_run(
        context, {"quality_mode": "draft_without_qa", "actor": "editor@example.com"}
    )


@when(parsers.parse('I create a generation run with quality_mode "{quality_mode}"'))
def create_generation_run_with_quality_mode(
    context: NoQaGenerationSliceContext, quality_mode: str
) -> None:
    """Submit a request with the requested quality mode."""
    post_no_qa_run(context, generation_payload(quality_mode=quality_mode))


@when("I poll the generation run until it reaches a terminal state")
def poll_generation_run_until_terminal(context: NoQaGenerationSliceContext) -> None:
    """Drain the in-process launcher and fetch terminal run and event state."""
    launcher = require(context.launcher, "generation launcher")
    context.runner.run(launcher.drain())
    location = context.responses[0].headers["Location"]
    context.run_response = context.runner.run(context.request("GET", location))
    run_id = context.run_response.json()["id"]
    context.events_response = context.runner.run(
        context.request("GET", f"/v1/generation-runs/{run_id}/events")
    )


@when("I fetch the episode TEI as application/tei+xml")
def fetch_episode_tei_as_xml(context: NoQaGenerationSliceContext) -> None:
    """Fetch the generated episode as a TEI attachment."""
    episode_id = context.responses[0].json()["episode_id"]
    context.tei_response = context.runner.run(
        context.request(
            "GET",
            f"/v1/episodes/{episode_id}/tei",
            headers={"Accept": "application/tei+xml"},
        )
    )


@then("the run creation responds 202 Accepted with a Location header")
def run_creation_returns_accepted(context: NoQaGenerationSliceContext) -> None:
    """Verify the asynchronous operation response metadata."""
    response = context.responses[0]
    assert_response_status(response, 202)
    location = response.headers.get("Location")
    assert location, f"expected a non-empty Location header, got {location!r}"


@then("the response carries a Retry-After header")
def response_carries_retry_after(context: NoQaGenerationSliceContext) -> None:
    """Verify the server supplies a polling interval."""
    retry_after = context.responses[0].headers["Retry-After"]
    assert retry_after == "1", f"expected Retry-After '1', got {retry_after!r}"


@then(
    parsers.parse(
        'the run is created with qa_status "{qa_status}" and my rationale recorded'
    )
)
def run_records_qa_status(context: NoQaGenerationSliceContext, qa_status: str) -> None:
    """Verify QA bypass provenance is represented on creation."""
    body = context.responses[0].json()
    assert body["qa_status"] == qa_status, f"QA status: {body['qa_status']!r}"
    assert body["skip_qa_rationale"] == generation_payload()["skip_qa_rationale"], (
        f"rationale: {body['skip_qa_rationale']!r}"
    )


@then(parsers.parse('the run status is "{status}"'))
def run_status_is(context: NoQaGenerationSliceContext, status: str) -> None:
    """Verify the polled run reached the expected terminal state."""
    observed_status = require(context.run_response, "run response").json()["status"]
    assert observed_status == status, f"run status: {observed_status!r}"


@then(parsers.parse('the event log contains a "{event_kind}" event'))
def event_log_contains(context: NoQaGenerationSliceContext, event_kind: str) -> None:
    """Verify the durable event stream contains the named event."""
    items = require(context.events_response, "event response").json()["items"]
    observed_kinds = {item["kind"] for item in items}
    assert event_kind in observed_kinds, f"event kinds: {observed_kinds!r}"


@then(parsers.parse('the response is a TEI-P5 attachment with qa_status "{qa_status}"'))
def response_is_tei_attachment(
    context: NoQaGenerationSliceContext, qa_status: str
) -> None:
    """Verify raw TEI download metadata and QA provenance."""
    assert_tei_response(
        require(context.tei_response, "TEI response"),
        require(context.run_response, "run response"),
        qa_status,
    )


@then("the TEI validates against the Episodic TEI-P5 profile")
def tei_validates(context: NoQaGenerationSliceContext) -> None:
    """Validate the downloaded document through the canonical TEI parser."""
    observed_title = parse_tei_header(
        require(context.tei_response, "TEI response").text
    ).title
    assert observed_title == "A deterministic no-QA draft", f"title: {observed_title}"


@then("both responses describe the same run id")
def responses_describe_same_run(context: NoQaGenerationSliceContext) -> None:
    """Verify an identical replay resolves to the original run."""
    first_run_id = context.responses[0].json()["id"]
    second_run_id = context.responses[1].json()["id"]
    assert first_run_id == second_run_id, f"replay run id: {second_run_id!r}"


@then("the replayed response carries the same Location and Retry-After")
def replay_preserves_polling_headers(context: NoQaGenerationSliceContext) -> None:
    """Verify replay retains long-running operation headers."""
    assert_replay_headers(context.responses[0], context.responses[1])


@then("the second response is 409 Conflict")
def second_response_is_conflict(context: NoQaGenerationSliceContext) -> None:
    """Verify changed input is rejected under the reused key."""
    no_qa_generation_slice_assertions.second_response_is_conflict(context)


@then("the response is 400 Bad Request")
def response_is_bad_request(context: NoQaGenerationSliceContext) -> None:
    """Verify malformed quality metadata is a bad request."""
    no_qa_generation_slice_assertions.response_is_bad_request(context)


@then("the response is 422 Unprocessable Entity")
def response_is_unprocessable(context: NoQaGenerationSliceContext) -> None:
    """Verify a recognized unsupported mode is unprocessable."""
    no_qa_generation_slice_assertions.response_is_unprocessable(context)


@then("the run records an error message and an error category")
def run_records_error(context: NoQaGenerationSliceContext) -> None:
    """Verify terminal failures expose stable diagnostic fields."""
    body = require(context.run_response, "run response").json()
    assert body["error_message"], f"error message: {body['error_message']!r}"
    assert body["error_category"], f"error category: {body['error_category']!r}"

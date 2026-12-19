"""Support for the no-QA source-to-script behavioural slice."""

import dataclasses as dc
import json
import typing as typ

import httpx

from episodic.api import create_app
from episodic.api.authorization import StaticBearerTokenAuthorization
from episodic.canonical.generation_graph_ports import QualityEvaluatorSet
from episodic.generation import InProcessGenerationRunLauncher
from episodic.generation.draft_script import (
    LLMDraftScriptGenerator,
    LLMDraftScriptGeneratorConfig,
)
from episodic.llm.openai_adapter import (
    OpenAICompatibleLLMAdapter,
    OpenAICompatibleLLMConfig,
)
from episodic.observability import NoopValueMetrics, PerfCounterClock
from episodic.orchestration import LangGraphContentGenerationGraph
from episodic.request_correlation_http import correlate_client
from tests.fixtures.api import build_api_dependencies
from tests.steps.vidaimock_harness import (
    start_vidaimock_process,
    terminate_process_gracefully,
)

if typ.TYPE_CHECKING:
    import asyncio
    import collections.abc as cabc
    import subprocess
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.api.dependencies import ApiDependencies

_VALID_DRAFT = json.dumps({
    "title": "A deterministic no-QA draft",
    "turns": [
        {"speaker": "host", "text": "Welcome to the generated episode."},
        {"speaker": "guest", "text": "The source supports this discussion."},
    ],
})
_AUTHORIZATION_TOKEN = "-".join(("no", "qa", "slice", "token"))
_AUTHORIZATION_HEADER = {"Authorization": f"Bearer {_AUTHORIZATION_TOKEN}"}


@dc.dataclass(slots=True)
class NoQaGenerationSliceContext:
    """Hold infrastructure and observations for one behavioural scenario."""

    session_factory: async_sessionmaker[AsyncSession]
    runner: asyncio.Runner
    process: subprocess.Popen[str] | None = None
    base_url: str = ""
    dependencies: ApiDependencies | None = None
    launcher: InProcessGenerationRunLauncher | None = None
    llm_adapter: OpenAICompatibleLLMAdapter | None = None
    llm_client: httpx.AsyncClient | None = None
    profile_id: str | None = None
    ingestion_job_id: str | None = None
    responses: list[httpx.Response] = dc.field(default_factory=list)
    run_response: httpx.Response | None = None
    events_response: httpx.Response | None = None
    tei_response: httpx.Response | None = None
    stderr_file: typ.TextIO | None = None
    episode_id: str | None = None
    initial_run_id: str | None = None
    initial_tei_version: int | None = None
    regeneration_responses: list[httpx.Response] = dc.field(default_factory=list)
    inference_requests: int = 0
    inference_bodies: list[bytes] = dc.field(default_factory=list)

    async def record_inference_request(self, request: httpx.Request) -> None:
        """Count one provider request and retain its body for boundary checks."""
        self.inference_requests += 1
        self.inference_bodies.append(request.content)

    async def request(
        self,
        method: str,
        path: str,
        *,
        headers: cabc.Mapping[str, str] | None = None,
        json: object | None = None,
    ) -> httpx.Response:
        """Issue one request against the in-process Falcon application."""
        dependencies = require(self.dependencies, "API dependencies")
        transport = httpx.ASGITransport(
            app=typ.cast("typ.Any", create_app(dependencies))
        )
        request_headers = _AUTHORIZATION_HEADER | (
            {} if headers is None else dict(headers)
        )
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            return await client.request(
                method,
                path,
                headers=request_headers,
                json=json,
            )

    async def close(self) -> None:
        """Release asynchronous resources owned by the scenario."""
        if self.launcher is not None:
            await self.launcher.shutdown()
        if self.llm_adapter is not None:
            await self.llm_adapter.aclose()

    def tear_down(self) -> None:
        """Release asynchronous resources and stop the Vidai Mock process."""
        try:
            self.runner.run(self.close())
        finally:
            if self.process is not None:
                terminate_process_gracefully(self.process, self.stderr_file)


@dc.dataclass(frozen=True, slots=True)
class ErrorEnvelopeExpectation:
    """Expected values for one standard API error envelope.

    Attributes
    ----------
    status : int
        Expected HTTP status code.
    code : str
        Expected machine-readable error code.
    message : str
        Expected human-readable error message.
    details : dict[str, object]
        Expected structured error details.
    """

    status: int
    code: str
    message: str
    details: dict[str, object]


def require[RequiredValue](
    value: RequiredValue | None,
    label: str,
) -> RequiredValue:
    """Return initialized scenario state or fail with a useful assertion."""
    assert value is not None, f"Expected {label} to be initialized."
    return value


def create_ingestion_job_with_source(
    context: NoQaGenerationSliceContext,
) -> None:
    """Persist a ready ingestion job with one deterministic source document."""
    profile_id = require(context.profile_id, "series profile")
    job = context.runner.run(
        context.request(
            "POST",
            "/v1/ingestion-jobs",
            headers={"Idempotency-Key": "no-qa-job"},
            json={"series_profile_id": profile_id},
        )
    )
    assert job.status_code == 201, job.text
    context.ingestion_job_id = job.json()["id"]
    source = context.runner.run(
        context.request(
            "POST",
            f"/v1/ingestion-jobs/{context.ingestion_job_id}/sources",
            headers={"Idempotency-Key": "no-qa-source"},
            json={
                "type": "source_uri",
                "source_uri": "https://example.test/source.txt",
                "source_type": "research_note",
                "weight": 1.0,
                "metadata": {"content": "A deterministic source for the episode."},
            },
        )
    )
    assert source.status_code == 201, source.text


def post_no_qa_run(
    context: NoQaGenerationSliceContext,
    payload: dict[str, object],
    key: str = "no-qa-run",
) -> httpx.Response:
    """Post an ingestion-job generation run and drain the launcher."""
    job_id = require(context.ingestion_job_id, "ingestion job")
    response = context.runner.run(
        context.request(
            "POST",
            f"/v1/ingestion-jobs/{job_id}/generation-runs",
            headers={"Idempotency-Key": key},
            json=payload,
        )
    )
    context.responses.append(response)
    launcher = require(context.launcher, "generation launcher")
    context.runner.run(launcher.drain())
    return response


def assert_response_status(response: httpx.Response, expected: int) -> None:
    """Assert an HTTP response status with its body as failure context."""
    assert response.status_code == expected, (
        f"expected HTTP {expected}, got {response.status_code}: {response.text}"
    )


def assert_error_envelope(
    response: httpx.Response,
    expected: ErrorEnvelopeExpectation,
) -> None:
    """Assert the standard API error envelope exactly.

    Parameters
    ----------
    response : httpx.Response
        HTTP response containing the error envelope to inspect.
    expected : ErrorEnvelopeExpectation
        Expected status and error-envelope field values.

    The error envelope must contain exactly ``code``, ``message``, and
    ``details``, with each value exactly matching ``expected.code``,
    ``expected.message``, and ``expected.details``, respectively.
    """
    assert_response_status(response, expected.status)
    payload = response.json()
    assert set(payload) == {"code", "message", "details"}, (
        f"error envelope keys: {payload!r}"
    )
    assert payload["code"] == expected.code, f"error code: {payload['code']!r}"
    assert payload["message"] == expected.message, (
        f"error message: {payload['message']!r}"
    )
    assert payload["details"] == expected.details, (
        f"error details: {payload['details']!r}"
    )


def assert_tei_response(
    response: httpx.Response,
    run_response: httpx.Response,
    qa_status: str,
) -> None:
    """Assert TEI attachment metadata and its QA provenance."""
    assert_response_status(response, 200)
    content_type = response.headers["content-type"]
    assert content_type.startswith("application/tei+xml"), (
        f"content type: {content_type}"
    )
    disposition = response.headers["content-disposition"]
    assert "attachment" in disposition, f"disposition: {disposition}"
    observed_qa_status = run_response.json()["qa_status"]
    assert observed_qa_status == qa_status, f"QA status: {observed_qa_status!r}"


def assert_replay_headers(first: httpx.Response, second: httpx.Response) -> None:
    """Assert an idempotent replay retains polling metadata."""
    first_headers = (first.headers["Location"], first.headers["Retry-After"])
    second_headers = (second.headers["Location"], second.headers["Retry-After"])
    assert first_headers == second_headers, f"replay headers: {second_headers!r}"


def configure_vidaimock(
    context: NoQaGenerationSliceContext,
    tmp_path: Path,
    *,
    response_template: str | None = None,
) -> None:
    """Start Vidai Mock and wire the real generator and launcher to it."""
    provider_dir = tmp_path / "providers"
    template_dir = tmp_path / "templates" / "draft"
    provider_dir.mkdir(parents=True)
    template_dir.mkdir(parents=True)
    _write_provider_config(provider_dir)
    if response_template is None:
        _write_response_template(template_dir)
    else:
        (template_dir / "response.json.j2").write_text(
            response_template,
            encoding="utf-8",
        )
    start_vidaimock_process(
        context,
        tmp_path,
        label="the no-QA generation-slice behavioural test",
    )

    context.llm_client = correlate_client(
        httpx.AsyncClient(event_hooks={"request": [context.record_inference_request]})
    )
    context.llm_adapter = OpenAICompatibleLLMAdapter(
        config=OpenAICompatibleLLMConfig(
            base_url=context.base_url,
            api_key="test-key",
            max_attempts=1,
        ),
        client=context.llm_client,
    )
    dependencies = build_api_dependencies(
        context.session_factory,
        authorization=StaticBearerTokenAuthorization(
            token=_AUTHORIZATION_TOKEN,
            principal_id="no-qa-slice-principal",
        ),
    )
    context.launcher = InProcessGenerationRunLauncher(
        uow_factory=dependencies.uow_factory,
        draft_generator=LLMDraftScriptGenerator(
            llm=context.llm_adapter,
            config=LLMDraftScriptGeneratorConfig(model="valid-draft"),
        ),
        content_graph=LangGraphContentGenerationGraph(
            QualityEvaluatorSet(()),
            metrics=NoopValueMetrics(),
            monotonic_clock=PerfCounterClock(),
        ),
    )
    context.dependencies = dc.replace(dependencies, launcher=context.launcher)


def select_malformed_completion(context: NoQaGenerationSliceContext) -> None:
    """Select the deterministic malformed provider response."""
    adapter = require(context.llm_adapter, "LLM adapter")
    launcher = require(context.launcher, "generation launcher")
    launcher.draft_generator = LLMDraftScriptGenerator(
        llm=adapter,
        config=LLMDraftScriptGeneratorConfig(model="malformed-draft"),
    )


def enable_provider_failure(context: NoQaGenerationSliceContext) -> None:
    """Force Vidai Mock to drop every provider request."""
    client = require(context.llm_client, "LLM HTTP client")
    client.headers["X-Vidai-Chaos-Drop"] = "100"


def generation_payload(**overrides: object) -> dict[str, object]:
    """Return the canonical no-QA creation request."""
    payload: dict[str, object] = {
        "quality_mode": "draft_without_qa",
        "skip_qa_rationale": "Prepare an editorial draft before QA.",
        "actor": "editor@example.com",
    }
    payload.update(overrides)
    return payload


def _write_provider_config(provider_dir: Path) -> None:
    """Write the draft provider configuration into the provider directory."""
    (provider_dir / "draft.yaml").write_text(
        "\n".join((
            'name: "draft"',
            'matcher: "/v1/chat/completions"',
            "request_mapping:",
            '  model: "{{ json.model }}"',
            'response_template: "draft/response.json.j2"',
        ))
        + "\n",
        encoding="utf-8",
    )


def _write_response_template(template_dir: Path) -> None:
    """Write the draft response template that serves malformed content on demand."""
    valid_content = json.dumps(_VALID_DRAFT)
    invalid_tei_draft = json.dumps({
        "title": "Invalid TEI draft",
        "turns": [{"speaker": "\u0001", "text": "Invalid XML speaker."}],
    })
    malformed_content = json.dumps(invalid_tei_draft)
    (template_dir / "response.json.j2").write_text(
        f"""{{
  "id": "chatcmpl-{{{{ uuid() }}}}",
  "created": {{{{ timestamp() }}}},
  "object": "chat.completion",
  "model": "{{{{ model }}}}",
  "choices": [{{"index": 0, "message": {{"role": "assistant", "content":
    {{% if model == "malformed-draft" %}}{malformed_content}
    {{% else %}}{valid_content}{{% endif %}}
  }}, "finish_reason": "stop"}}],
  "usage": {{"prompt_tokens": 20, "completion_tokens": 12, "total_tokens": 32}}
}}
""",
        encoding="utf-8",
    )

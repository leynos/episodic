"""Behavioural coverage for request correlation across the provider boundary."""

import json
from pathlib import Path  # ruff: ignore[typing-only-standard-library-import] - pytest resolves step annotations at runtime.

from falcon_correlate import default_uuid_validator
from pytest_bdd import given, scenario, then

from episodic.canonical.tei import parse_tei_header
from episodic.request_correlation import (
    CORRELATION_ID_PATTERN,
    DEFAULT_CORRELATION_HEADER_NAME,
)
from tests.steps.no_qa_generation_slice_support import (
    NoQaGenerationSliceContext,
    configure_vidaimock,
    require,
)

_FEATURE = "../features/request_correlation_provider.feature"
_ABSENT = "ABSENT"


@scenario(
    _FEATURE,
    "The provider receives the same correlation identifier as the response",
)
def test_provider_receives_request_correlation_identifier() -> None:
    """Run the provider echo-back scenario."""


def _echoing_response_template(header_name: str) -> str:
    """Return a Tera template that echoes *header_name* into the draft title."""
    header_key = header_name.lower()
    echo_title = f"{{{{ headers['{header_key}'] | default(value='{_ABSENT}') }}}}"
    draft = json.dumps({
        "title": echo_title,
        "turns": [{"speaker": "host", "text": "Provider echo."}],
    })
    escaped_draft = json.dumps(draft)
    return (
        "{\n"
        '  "id": "chatcmpl-{{ uuid() }}",\n'
        '  "created": {{ timestamp() }},\n'
        '  "object": "chat.completion",\n'
        '  "model": "{{ model }}",\n'
        '  "choices": [{"index": 0, "message": {"role": "assistant", "content": '
        f"{escaped_draft}"
        '}, "finish_reason": "stop"}],\n'
        '  "usage": {"prompt_tokens": 20, "completion_tokens": 12, '
        '"total_tokens": 32}\n'
        "}\n"
    )


@given("a Vidai Mock inference server echoes the correlation header into its draft")
def vidaimock_echoes_correlation_header(
    generation_slice_context: NoQaGenerationSliceContext,
    tmp_path: Path,
) -> None:
    """Start Vidai Mock with a template that echoes the correlation header."""
    configure_vidaimock(
        generation_slice_context,
        tmp_path,
        response_template=_echoing_response_template(DEFAULT_CORRELATION_HEADER_NAME),
    )


@then("the provider-observed correlation identifier equals the response header")
def provider_observed_identifier_equals_response_header(
    generation_slice_context: NoQaGenerationSliceContext,
) -> None:
    """Assert the provider saw the same identifier echoed to the caller."""
    response = generation_slice_context.responses[0]
    assert response.status_code == 202, response.text
    header_values = response.headers.get_list(DEFAULT_CORRELATION_HEADER_NAME)
    assert len(header_values) == 1, (
        f"expected one {DEFAULT_CORRELATION_HEADER_NAME} header, got {header_values!r}"
    )
    response_identifier = header_values[0]
    assert response_identifier != _ABSENT, (
        "the response must carry a correlation identifier"
    )
    assert CORRELATION_ID_PATTERN.fullmatch(response_identifier) is not None, (
        f"response identifier {response_identifier!r} must satisfy the contract"
    )
    assert default_uuid_validator(response_identifier), (
        "a generated response identifier must be a UUID-form identifier"
    )
    tei_response = require(generation_slice_context.tei_response, "TEI response")
    assert tei_response.status_code == 200, tei_response.text
    provider_identifier = parse_tei_header(tei_response.text).title
    assert provider_identifier != _ABSENT, (
        "the provider request must carry the correlation header"
    )
    assert provider_identifier == response_identifier, (
        "the provider-observed identifier must equal the response header: "
        f"{provider_identifier!r} != {response_identifier!r}"
    )

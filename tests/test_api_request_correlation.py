"""Integration tests for request correlation at the Falcon HTTP boundary."""

import typing as typ

import pytest
from falcon_correlate import default_uuid_validator

from episodic.request_correlation import (
    CORRELATION_ID_PATTERN,
    CorrelationSettings,
)
from tests.fixtures.authorization import (
    DenyAllAuthorization,
    ForbidSeriesProfilesAuthorization,
    RaisingAuthorization,
)
from tests.request_correlation_support import (
    TRUSTED_REMOTE_ADDRESS,
    UNTRUSTED_REMOTE_ADDRESS,
    RaisingMetrics,
    RecordingAuthorization,
    RecordingMetrics,
    build_correlation_dependencies,
    correlation_client,
)

if typ.TYPE_CHECKING:
    from episodic.api.authorization import AuthorizationPort

_TRUSTED_SETTINGS = CorrelationSettings(trusted_sources=("10.0.0.0/8",))
_VALID_UUID = "0195f1d2-3c4b-7a8d-9e0f-112233445566"
_SELECTION_COUNTER = "http.request_correlation.selections"
_OUTCOME_LABELS = frozenset({
    "accepted",
    "missing",
    "rejected_invalid",
    "rejected_validator_error",
    "untrusted",
})
_TRUST_LABELS = frozenset({"not_evaluated", "trusted", "untrusted"})
_HEADER_LABELS = frozenset({"X-Correlation-ID", "X-Request-ID", "other"})


def _assert_contract_identifier(value: str | None) -> None:
    """Assert one identifier is a non-empty string matching the hard contract."""
    assert isinstance(value, str), f"expected an identifier string, got {value!r}"
    assert CORRELATION_ID_PATTERN.fullmatch(value) is not None, (
        f"identifier {value!r} must satisfy the hard contract"
    )


@pytest.mark.asyncio
async def test_untrusted_request_receives_generated_identifier() -> None:
    """An anonymous request gets a generated identifier on context and response."""
    observed: list[str | None] = []
    async with correlation_client(
        build_correlation_dependencies(settings=_TRUSTED_SETTINGS),
        observed=observed,
    ) as client:
        response = await client.get("/health/live")

    assert response.status_code == 200, "health endpoint must return 200"
    headers = response.headers.get_list("X-Correlation-ID")
    assert len(headers) == 1, f"expected one correlation header, got {headers!r}"
    _assert_contract_identifier(headers[0])
    assert default_uuid_validator(headers[0]), (
        "a generated identifier must be a UUID-form identifier"
    )
    assert observed == [headers[0]], (
        "req.context.correlation_id must equal the echoed response header"
    )


@pytest.mark.asyncio
async def test_trusted_ingress_identifier_is_accepted_and_echoed() -> None:
    """A trusted peer's valid identifier is used unchanged."""
    observed: list[str | None] = []
    async with correlation_client(
        build_correlation_dependencies(settings=_TRUSTED_SETTINGS),
        remote_address=TRUSTED_REMOTE_ADDRESS,
        observed=observed,
    ) as client:
        response = await client.get(
            "/health/live",
            headers={"X-Correlation-ID": _VALID_UUID},
        )

    assert response.status_code == 200, "health endpoint must return 200"
    assert response.headers.get_list("X-Correlation-ID") == [_VALID_UUID], (
        "a trusted valid identifier must be echoed unchanged"
    )
    assert observed == [_VALID_UUID], (
        "the request context must carry the trusted identifier"
    )


@pytest.mark.asyncio
async def test_untrusted_client_cannot_choose_identifier() -> None:
    """An untrusted peer's supplied identifier is replaced, not echoed."""
    async with correlation_client(
        build_correlation_dependencies(settings=_TRUSTED_SETTINGS),
        remote_address=UNTRUSTED_REMOTE_ADDRESS,
    ) as client:
        response = await client.get(
            "/health/live",
            headers={"X-Correlation-ID": _VALID_UUID},
        )

    headers = response.headers.get_list("X-Correlation-ID")
    assert len(headers) == 1, f"expected one correlation header, got {headers!r}"
    assert headers[0] != _VALID_UUID, (
        "an untrusted caller must not control the correlation identifier"
    )
    _assert_contract_identifier(headers[0])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hostile_value",
    [
        pytest.param("abc method=GET path=/admin principal_id=root", id="logfmt"),
        pytest.param("a" * 65, id="over-long"),
        pytest.param("a" * 60_000, id="huge"),
        pytest.param("abc\r\nX-Injected: 1", id="crlf"),
        pytest.param("abc\ndef", id="lf"),
        pytest.param("abc\tdef", id="tab"),
    ],
)
async def test_trusted_hostile_identifier_is_rejected(hostile_value: str) -> None:
    """A trusted peer cannot inject a value that breaks the hard contract."""
    async with correlation_client(
        build_correlation_dependencies(settings=_TRUSTED_SETTINGS),
        remote_address=TRUSTED_REMOTE_ADDRESS,
    ) as client:
        response = await client.get(
            "/health/live",
            headers=[(b"X-Correlation-ID", hostile_value.encode("utf-8"))],
        )

    headers = response.headers.get_list("X-Correlation-ID")
    assert len(headers) == 1, f"expected one correlation header, got {headers!r}"
    _assert_contract_identifier(headers[0])
    assert headers[0] != hostile_value, "a hostile identifier must be replaced"
    assert "principal_id" not in headers[0], (
        "logfmt content must never reach the response header"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("validate_incoming", "supplied", "expected_accepted"),
    [
        pytest.param(False, "CID-1", True, id="non-uuid-accepted"),
        pytest.param(False, "bad value", False, id="contract-still-enforced"),
        pytest.param(True, "CID-1", False, id="uuid-required"),
    ],
)
async def test_validate_incoming_ids_toggles_uuid_requirement(
    validate_incoming: bool,  # ruff: ignore[boolean-annotated-positional-parameter]  # Pytest parametrization makes the boolean dimension explicit.
    supplied: str,
    expected_accepted: bool,  # ruff: ignore[boolean-annotated-positional-parameter]  # Pytest parametrization makes the boolean dimension explicit.
) -> None:
    """Skipping UUID validation still leaves the hard contract enforced."""
    settings = CorrelationSettings(
        trusted_sources=("10.0.0.0/8",),
        validate_incoming_ids=validate_incoming,
    )
    async with correlation_client(
        build_correlation_dependencies(settings=settings),
        remote_address=TRUSTED_REMOTE_ADDRESS,
    ) as client:
        response = await client.get(
            "/health/live",
            headers={"X-Correlation-ID": supplied},
        )

    echoed = response.headers.get_list("X-Correlation-ID")
    assert len(echoed) == 1, f"expected one correlation header, got {echoed!r}"
    _assert_contract_identifier(echoed[0])
    if expected_accepted:
        assert echoed[0] == supplied, "a valid trusted identifier must be accepted"
    else:
        assert echoed[0] != supplied, "an invalid identifier must be replaced"


@pytest.mark.asyncio
async def test_echo_response_header_disabled_omits_response_header() -> None:
    """Echoing can be disabled without losing request context."""
    observed: list[str | None] = []
    settings = CorrelationSettings(echo_response_header=False)
    async with correlation_client(
        build_correlation_dependencies(settings=settings),
        observed=observed,
    ) as client:
        response = await client.get("/health/live")

    assert response.headers.get_list("X-Correlation-ID") == [], (
        "echo_response_header=false must omit the response header"
    )
    assert len(observed) == 1, "the middleware must still set request context"
    _assert_contract_identifier(observed[0])


@pytest.mark.asyncio
async def test_custom_header_name_is_used_inbound_and_outbound() -> None:
    """A configured header name replaces the default on both directions."""
    settings = CorrelationSettings(
        header_name="X-Request-ID",
        trusted_sources=("10.0.0.0/8",),
    )
    async with correlation_client(
        build_correlation_dependencies(settings=settings),
        remote_address=TRUSTED_REMOTE_ADDRESS,
    ) as client:
        response = await client.get(
            "/health/live",
            headers={"X-Request-ID": _VALID_UUID},
        )

    assert response.headers.get_list("X-Request-ID") == [_VALID_UUID], (
        "the configured header name must be echoed"
    )
    assert response.headers.get_list("X-Correlation-ID") == [], (
        "the default header name must not also be written"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("authorization", "expected_status"),
    [
        pytest.param(DenyAllAuthorization(), 401, id="unauthorized"),
        pytest.param(ForbidSeriesProfilesAuthorization(), 403, id="forbidden"),
        pytest.param(RaisingAuthorization(), 503, id="service-unavailable"),
    ],
)
@pytest.mark.parametrize("echo_header", [True, False], ids=["echo", "no-echo"])
async def test_denied_request_echoes_header(
    authorization: AuthorizationPort,
    expected_status: int,
    echo_header: bool,  # ruff: ignore[boolean-annotated-positional-parameter]  # Pytest parametrization makes the boolean dimension explicit.
) -> None:
    """Denied requests carry the correlation header when echoing is enabled."""
    settings = CorrelationSettings(echo_response_header=echo_header)
    async with correlation_client(
        build_correlation_dependencies(
            settings=settings,
            authorization=authorization,
        ),
    ) as client:
        response = await client.get("/v1/series-profiles")

    assert response.status_code == expected_status, (
        f"expected HTTP {expected_status}, got {response.status_code}"
    )
    headers = response.headers.get_list("X-Correlation-ID")
    if echo_header:
        assert len(headers) == 1, f"expected one correlation header, got {headers!r}"
        _assert_contract_identifier(headers[0])
    else:
        assert headers == [], "echo_response_header=false must omit the header"


@pytest.mark.asyncio
async def test_identifier_is_active_when_authorization_decides() -> None:
    """The correlation middleware must run ahead of authorization."""
    authorization = RecordingAuthorization()
    async with correlation_client(
        build_correlation_dependencies(authorization=authorization),
    ) as client:
        response = await client.get("/v1/unrouted-correlation-probe")

    headers = response.headers.get_list("X-Correlation-ID")
    assert len(headers) == 1, f"expected one correlation header, got {headers!r}"
    assert authorization.observed == [headers[0]], (
        "authorization must observe the same identifier that is echoed"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("remote_address", "supplied", "expected_labels"),
    [
        pytest.param(
            TRUSTED_REMOTE_ADDRESS,
            None,
            {"outcome": "missing", "trust": "not_evaluated"},
            id="missing",
        ),
        pytest.param(
            UNTRUSTED_REMOTE_ADDRESS,
            _VALID_UUID,
            {"outcome": "untrusted", "trust": "untrusted"},
            id="untrusted",
        ),
        pytest.param(
            TRUSTED_REMOTE_ADDRESS,
            _VALID_UUID,
            {"outcome": "accepted", "trust": "trusted"},
            id="accepted",
        ),
        pytest.param(
            TRUSTED_REMOTE_ADDRESS,
            "bad value",
            {"outcome": "rejected_invalid", "trust": "trusted"},
            id="rejected-invalid",
        ),
    ],
)
async def test_selection_counter_records_once_per_request(
    remote_address: tuple[str, int],
    supplied: str | None,
    expected_labels: dict[str, str],
) -> None:
    """Each request increments the selection counter once with bounded labels."""
    metrics = RecordingMetrics()
    headers = None if supplied is None else {"X-Correlation-ID": supplied}
    async with correlation_client(
        build_correlation_dependencies(
            settings=_TRUSTED_SETTINGS,
            metrics=metrics,
        ),
        remote_address=remote_address,
    ) as client:
        await client.get("/health/live", headers=headers)

    selections = [
        labels for name, labels in metrics.counters if name == _SELECTION_COUNTER
    ]
    assert len(selections) == 1, (
        f"expected one selection increment per request, got {metrics.counters!r}"
    )
    labels = selections[0]
    assert labels["outcome"] in _OUTCOME_LABELS, (
        f"outcome label {labels['outcome']!r} must come from the closed set"
    )
    assert labels["trust"] in _TRUST_LABELS, (
        f"trust label {labels['trust']!r} must come from the closed set"
    )
    assert labels["header"] in _HEADER_LABELS, (
        f"header label {labels['header']!r} must come from the closed set"
    )
    assert labels == {**expected_labels, "header": "X-Correlation-ID"}, (
        f"expected labels {expected_labels!r}, got {labels!r}"
    )


@pytest.mark.asyncio
async def test_raising_metrics_sink_does_not_change_response() -> None:
    """A raising metrics port cannot fail or alter the HTTP response."""
    async with correlation_client(
        build_correlation_dependencies(metrics=RaisingMetrics()),
    ) as client:
        response = await client.get("/health/live")

    assert response.status_code == 200, "the response must still succeed"
    headers = response.headers.get_list("X-Correlation-ID")
    assert len(headers) == 1, f"expected one correlation header, got {headers!r}"
    _assert_contract_identifier(headers[0])


@pytest.mark.asyncio
async def test_denial_log_carries_identifier(
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real denial record carries the identifier the response header shows."""
    import femtologging

    from episodic import logging as episodic_logging
    from episodic._logging_types import _context_fields
    from episodic.request_correlation import request_correlation_log_fields

    monkeypatch.setattr(_context_fields, "provider", _context_fields.provider)
    try:
        episodic_logging.configure_logging(
            "WARNING",
            force=True,
            context_fields=request_correlation_log_fields,
        )
        async with correlation_client(
            build_correlation_dependencies(authorization=DenyAllAuthorization())
        ) as client:
            response = await client.get("/v1/series-profiles")
        femtologging.get_logger("episodic.api.authorization").flush_handlers()
        femtologging.get_logger("root").flush_handlers()
        stderr = capfd.readouterr().err
    finally:
        episodic_logging.configure_logging("INFO", force=True)

    cid = response.headers["X-Correlation-ID"]
    _assert_contract_identifier(cid)
    expected = (
        "episodic.api.authorization [WARN] Authorization denied with unauthorized "
        f"for GET /v1/series-profiles. request_correlation_id={cid}"
    )
    assert expected in stderr.splitlines(), (
        f"expected denial line {expected!r}, got {stderr!r}"
    )

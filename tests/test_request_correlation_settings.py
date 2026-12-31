"""Tests for request-correlation settings and the upstream header default."""

import typing as typ

import pytest
from falcon_correlate import CorrelationIDConfig

from episodic.request_correlation import (
    CORRELATION_ID_PATTERN,
    DEFAULT_CORRELATION_HEADER_NAME,
    REQUEST_CORRELATION_LOG_FIELD,
    CorrelationConfigurationError,
    CorrelationSettings,
    load_correlation_settings,
    validate_correlation_header_name,
)

if typ.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion


def test_default_header_matches_upstream() -> None:
    """The upstream default correlation header name stays pinned."""
    assert CorrelationIDConfig().header_name == "X-Correlation-ID", (
        "the upstream default correlation header name must stay X-Correlation-ID"
    )
    assert DEFAULT_CORRELATION_HEADER_NAME == "X-Correlation-ID", (
        "the seam header constant must match the upstream default"
    )
    assert REQUEST_CORRELATION_LOG_FIELD == "request_correlation_id", (
        "the log field must stay distinct from the domain correlation_id"
    )


@pytest.mark.parametrize(
    ("pattern_input", "expected"),
    [
        pytest.param("abc", True, id="letters"),
        pytest.param("a" * 64, True, id="max-length"),
        pytest.param("a" * 65, False, id="too-long"),
        pytest.param("", False, id="empty"),
        pytest.param("abc def", False, id="space"),
        pytest.param("abc\n", False, id="newline"),
        pytest.param("abc method=GET", False, id="logfmt-injection"),
        pytest.param("abc=def", False, id="equals"),
        pytest.param("abc/def", False, id="slash"),
        pytest.param("abc:def", False, id="colon"),
        pytest.param("0195f1d2-3c4b-7a8d-9e0f-112233445566", True, id="hyphenated"),
    ],
)
def test_correlation_id_pattern_enforces_hard_contract(
    pattern_input: str,
    expected: bool,  # ruff: ignore[boolean-annotated-positional-parameter]  # Pytest parametrization makes the boolean dimension explicit.
) -> None:
    """The hard contract admits only bounded token characters."""
    assert bool(CORRELATION_ID_PATTERN.fullmatch(pattern_input)) is expected, (
        "the hard contract must only admit 1-64 token characters"
    )


def test_settings_defaults_are_safe() -> None:
    """Default settings trust no source and validate incoming identifiers."""
    settings = CorrelationSettings()

    assert settings.header_name == DEFAULT_CORRELATION_HEADER_NAME, (
        "the default header name must be X-Correlation-ID"
    )
    assert not settings.trusted_sources, "the default trusted-source list must be empty"
    assert settings.validate_incoming_ids is True, (
        "incoming identifier validation must default on"
    )
    assert settings.echo_response_header is True, (
        "response header echoing must default on"
    )
    assert hash(settings) == hash(CorrelationSettings()), (
        "settings must remain hashable"
    )


def test_settings_coercion_of_list_trusted_sources_is_hashable() -> None:
    """A list of trusted sources is coerced to a tuple for hashing."""
    settings = CorrelationSettings(
        trusted_sources=typ.cast("tuple[str, ...]", ["10.0.0.1"])
    )

    assert settings.trusted_sources == ("10.0.0.1",), (
        "trusted_sources must be coerced to a tuple"
    )
    assert hash(settings) is not None, "coerced settings must be hashable"


@pytest.mark.parametrize(
    ("field_value", "expected_match"),
    [
        pytest.param("", "header", id="empty-header"),
        pytest.param("   ", "header", id="whitespace-header"),
        pytest.param("X Correlation", "valid HTTP header", id="space"),
        pytest.param("X-Correlation-ID:", "valid HTTP header", id="colon"),
        pytest.param("X-Correlation\r\nID", "valid HTTP header", id="crlf"),
        pytest.param("héader", "valid HTTP header", id="non-ascii"),
        pytest.param("traceparent", "traceparent", id="traceparent"),
        pytest.param("tracestate", "tracestate", id="tracestate"),
        pytest.param("Authorization", "conflicts", id="authorization"),
        pytest.param("content-type", "conflicts", id="content-type"),
        pytest.param("Host", "conflicts", id="host"),
        pytest.param("Cookie", "conflicts", id="cookie"),
        pytest.param("X-Forwarded-For", "conflicts", id="forwarded"),
    ],
)
def test_settings_reject_invalid_header_names(
    field_value: str,
    expected_match: str,
) -> None:
    """Invalid header names are rejected at construction."""
    with pytest.raises(CorrelationConfigurationError, match=expected_match):
        CorrelationSettings(header_name=field_value)


def test_public_header_validator_normalizes_and_rejects() -> None:
    """The public validator shares the settings header-name contract."""
    assert validate_correlation_header_name("  X-Request-ID  ") == "X-Request-ID", (
        "the public validator must normalize surrounding whitespace"
    )
    with pytest.raises(CorrelationConfigurationError, match="valid HTTP header"):
        validate_correlation_header_name("X Bad Header")


def test_build_backend_config_forwards_recorder_without_exposing_private_state() -> (
    None
):
    """The public backend-config builder preserves settings and sets the recorder."""
    settings = CorrelationSettings(
        header_name="X-Request-ID",
        trusted_sources=("10.0.0.0/8",),
        validate_incoming_ids=False,
        echo_response_header=False,
    )
    events: list[object] = []

    def record(event: object) -> None:
        """Capture selection events passed to the recorder."""
        events.append(event)

    config = settings.build_backend_config(metrics_recorder=record)

    assert config.header_name == "X-Request-ID", (
        "the backend configuration must keep the normalized header name"
    )
    assert config.trusted_sources == frozenset({"10.0.0.0/8"}), (
        "the backend configuration must keep trusted sources"
    )
    assert config.echo_header_in_response is False, (
        "the backend configuration must keep the response echo setting"
    )
    assert config.metrics_recorder is record, (
        "the backend configuration must adopt the public recorder argument"
    )
    assert not hasattr(settings, "backend_config"), (
        "the backend configuration field must stay private"
    )


def test_load_settings_rejects_conflicting_header_name() -> None:
    """An environment override cannot select an HTTP or provider header."""
    with pytest.raises(CorrelationConfigurationError, match="conflicts"):
        load_correlation_settings({"API_CORRELATION_HEADER_NAME": "Authorization"})


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("not-an-ip", id="malformed"),
        pytest.param("10.0.0.5/24", id="host-bits-set"),
        pytest.param("", id="empty"),
        pytest.param("   ", id="whitespace"),
    ],
)
def test_settings_reject_invalid_trusted_sources(source: str) -> None:
    """Malformed trusted sources are rejected at construction."""
    with pytest.raises(CorrelationConfigurationError):
        CorrelationSettings(trusted_sources=(source,))


def test_settings_accept_mixed_ipv4_and_ipv6_sources() -> None:
    """Valid IPv4, IPv6, and CIDR sources construct successfully."""
    settings = CorrelationSettings(
        trusted_sources=("10.0.0.1", "192.168.0.0/16", "2001:db8::/32")
    )

    assert settings.trusted_sources == (
        "10.0.0.1",
        "192.168.0.0/16",
        "2001:db8::/32",
    ), "valid trusted sources must be retained in order"


def test_settings_reject_bare_string_trusted_sources() -> None:
    """A bare string is not accepted as a trusted-source iterable."""
    with pytest.raises(CorrelationConfigurationError):
        CorrelationSettings(trusted_sources=typ.cast("tuple[str, ...]", "10.0.0.1"))


def test_load_correlation_settings_parses_environment() -> None:
    """Environment variables configure the settings with safe defaults."""
    settings = load_correlation_settings({
        "API_CORRELATION_HEADER_NAME": " X-Trace-ID ",
        "API_CORRELATION_TRUSTED_SOURCES": " 10.0.0.0/8 , ,192.168.1.1,",
        "API_CORRELATION_VALIDATE_INCOMING": "false",
        "API_CORRELATION_ECHO_RESPONSE_HEADER": "no",
    })

    assert settings == CorrelationSettings(
        header_name="X-Trace-ID",
        trusted_sources=("10.0.0.0/8", "192.168.1.1"),
        validate_incoming_ids=False,
        echo_response_header=False,
    ), "environment parsing must normalize and strip list entries"


def test_load_correlation_settings_with_empty_environment_uses_defaults() -> None:
    """An empty environment resolves to the safe defaults."""
    assert load_correlation_settings({}) == CorrelationSettings(), (
        "an empty environment must produce default settings"
    )


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        pytest.param("API_CORRELATION_VALIDATE_INCOMING", "maybe", id="validate"),
        pytest.param("API_CORRELATION_ECHO_RESPONSE_HEADER", "perhaps", id="echo"),
    ],
)
def test_load_correlation_settings_rejects_invalid_booleans(
    variable: str,
    value: str,
) -> None:
    """Non-boolean values for boolean settings raise a configuration error."""
    with pytest.raises(CorrelationConfigurationError, match=variable):
        load_correlation_settings({variable: value})


def _settings_snapshot(environment: dict[str, str]) -> dict[str, object]:
    """Return the resolved settings fields for snapshot comparison."""
    settings = load_correlation_settings(environment)
    return {
        "echo_response_header": settings.echo_response_header,
        "header_name": settings.header_name,
        "trusted_sources": list(settings.trusted_sources),
        "validate_incoming_ids": settings.validate_incoming_ids,
    }


def test_correlation_settings_environment_snapshot(
    snapshot: SnapshotAssertion,
) -> None:
    """Representative environments match a recorded operator-facing snapshot."""
    rendered = {
        "empty": _settings_snapshot({}),
        "production": _settings_snapshot({
            "API_CORRELATION_HEADER_NAME": "X-Correlation-ID",
            "API_CORRELATION_TRUSTED_SOURCES": "10.0.0.0/8,192.168.0.0/16",
            "API_CORRELATION_VALIDATE_INCOMING": "true",
            "API_CORRELATION_ECHO_RESPONSE_HEADER": "true",
        }),
        "header_override": _settings_snapshot({
            "API_CORRELATION_HEADER_NAME": "X-Request-ID",
        }),
    }

    assert len({repr(value) for value in rendered.values()}) == 3, (
        "the three snapshot variants must differ"
    )
    assert rendered == snapshot, (
        "resolved correlation settings must match the recorded snapshot"
    )

"""Property tests for the HTTP request-correlation contract (INV-1)."""

import dataclasses as dc
import functools
import ipaddress
import string
import typing as typ

import httpx
import pytest
from falcon_correlate import default_uuid_validator
from hypothesis import example, given, settings
from hypothesis import strategies as st

from episodic.api import create_app
from episodic.request_correlation import CORRELATION_ID_PATTERN, CorrelationSettings
from tests.request_correlation_support import build_correlation_dependencies

if typ.TYPE_CHECKING:
    from falcon import asgi
    from httpx._transports.asgi import _ASGIApp

_PROBE_PATH = "/__test/correlation-context"
_TRUSTED_SOURCES = ("10.0.0.0/8", "192.168.1.0/24")
_PEERS = (
    "10.0.0.5",
    "10.245.100.7",
    "192.168.1.20",
    "203.0.113.9",
    "198.51.100.7",
)
_VALID_UUID = "0195f1d2-3c4b-7a8d-9e0f-112233445566"
_HEADER_VALUES = (
    _VALID_UUID,
    "0195f1d23c4b7a8d9e0f112233445566",
    "0195F1D2-3C4B-7A8D-9E0F-112233445566",
    "550e8400-e29b-41d4-a716-446655440000",
    "CID-1",
    "abc",
    "not-a-uuid",
    "",
    "   ",
    "\t",
    " abc=def ",
    "a" * 65,
    "a" * 60_000,
    "abc\r\ndef",
    "abc\ndef",
    "abc\tdef",
    "abc def",
    "abc=def",
    "café",
    "  " + _VALID_UUID + "  ",
)
_ALLOWED_IDENTIFIER_CHARS = frozenset(string.ascii_letters + string.digits + "_-")
_TEXT_ALPHABET = st.characters(blacklist_categories=("Cs",))
_HEADER_STRATEGY = st.one_of(
    st.none(),
    st.sampled_from(_HEADER_VALUES),
    st.text(alphabet=_TEXT_ALPHABET, max_size=80),
)


@dc.dataclass(frozen=True, slots=True)
class _ProbeCase:
    """One HTTP request-correlation scenario under test."""

    supplied: str | None
    peer: str
    validate_incoming: bool
    echo_response: bool
    header_name: str

    def settings(self) -> CorrelationSettings:
        """Build the correlation settings for this scenario."""
        return CorrelationSettings(
            header_name=self.header_name,
            trusted_sources=_TRUSTED_SOURCES,
            validate_incoming_ids=self.validate_incoming,
            echo_response_header=self.echo_response,
        )


_PROBE_CASE_STRATEGY = st.builds(
    _ProbeCase,
    supplied=_HEADER_STRATEGY,
    peer=st.sampled_from(_PEERS),
    validate_incoming=st.booleans(),
    echo_response=st.booleans(),
    header_name=st.sampled_from(("X-Correlation-ID", "X-Request-ID", "X-Trace-ID")),
)


class _ContextEchoResource:
    """Return the selected correlation identifier from request context."""

    async def on_get(self, req: asgi.Request, resp: asgi.Response) -> None:
        """Write the request context's correlation identifier as JSON."""
        resp.media = {"correlation_id": getattr(req.context, "correlation_id", None)}


@functools.lru_cache(maxsize=16)
def _build_probe_app(settings: CorrelationSettings) -> asgi.App:
    """Build an app with a probe route that exposes request context."""
    app = create_app(build_correlation_dependencies(settings=settings))
    app.add_route(_PROBE_PATH, _ContextEchoResource())
    return app


def _is_contract_shaped(identifier: str) -> bool:
    """Return whether *identifier* has bounded token characters independent of the regex."""
    return 1 <= len(identifier) <= 64 and all(
        char in _ALLOWED_IDENTIFIER_CHARS for char in identifier
    )


def _classify_selection(case: _ProbeCase, settings: CorrelationSettings) -> str:
    """Classify one request into missing, untrusted, accepted, or invalid."""
    normalized = "" if case.supplied is None else case.supplied.strip()
    if not normalized:
        return "missing"
    peer_address = ipaddress.ip_address(case.peer)
    is_trusted = any(
        peer_address in ipaddress.ip_network(source)
        for source in settings.trusted_sources
    )
    if not is_trusted:
        return "untrusted"
    if not _is_contract_shaped(normalized):
        return "rejected_invalid"
    if settings.validate_incoming_ids and not default_uuid_validator(normalized):
        return "rejected_invalid"
    return "accepted"


async def _request_probe(
    settings: CorrelationSettings,
    case: _ProbeCase,
) -> tuple[httpx.Response, str | None]:
    """Drive one probe request through the ASGI app with a controlled peer."""
    app = _build_probe_app(settings)
    transport = httpx.ASGITransport(
        app=typ.cast("_ASGIApp", app),
        client=(case.peer, 5000),
    )
    headers = (
        None
        if case.supplied is None
        else [(case.header_name.encode("ascii"), case.supplied.encode("utf-8"))]
    )
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        response = await client.get(_PROBE_PATH, headers=headers)
    body = typ.cast("dict[str, object]", response.json())
    context_id = body.get("correlation_id")
    return response, typ.cast("str | None", context_id)


def _assert_postcondition(
    case: _ProbeCase,
    settings: CorrelationSettings,
    response: httpx.Response,
    context_id: str | None,
) -> None:
    """Assert the class-specific postcondition for one selection outcome."""
    selection_class = _classify_selection(case, settings)
    assert response.status_code == 200, f"probe returned {response.status_code}"
    assert isinstance(context_id, str), (
        f"request context must carry a string identifier, got {context_id!r}"
    )
    assert _is_contract_shaped(context_id), (
        f"identifier {context_id!r} violates the independent lexical contract"
    )
    assert CORRELATION_ID_PATTERN.fullmatch(context_id) is not None, (
        f"identifier {context_id!r} violates the production hard contract"
    )
    response_headers = response.headers.get_list(case.header_name)
    if settings.echo_response_header:
        assert response_headers == [context_id], (
            "the response must echo exactly one header equal to request context"
        )
    else:
        assert response_headers == [], (
            "echo_response_header=false must write no response header"
        )

    normalized = "" if case.supplied is None else case.supplied.strip()
    match selection_class:
        case "accepted":
            assert context_id == normalized, (
                "a trusted valid identifier must be preserved"
            )
        case "missing":
            assert default_uuid_validator(context_id), (
                "a missing identifier must be replaced with a generated UUID"
            )
        case "untrusted" | "rejected_invalid":
            assert context_id != normalized, (
                f"{selection_class} selection must not echo the supplied identifier"
            )
        case _:  # pragma: no cover - defensive guard for an unknown class.
            msg = f"unknown selection class {selection_class!r}"
            raise AssertionError(msg)


@given(case=_PROBE_CASE_STRATEGY)
@settings(max_examples=100, deadline=None)
@example(
    case=_ProbeCase(
        supplied=_VALID_UUID,
        peer="10.0.0.5",
        validate_incoming=True,
        echo_response=True,
        header_name="X-Correlation-ID",
    )
)
@example(
    case=_ProbeCase(
        supplied=_VALID_UUID,
        peer="203.0.113.9",
        validate_incoming=True,
        echo_response=True,
        header_name="X-Correlation-ID",
    )
)
@example(
    case=_ProbeCase(
        supplied="abc method=GET path=/admin principal_id=root",
        peer="10.0.0.5",
        validate_incoming=True,
        echo_response=True,
        header_name="X-Correlation-ID",
    )
)
@example(
    case=_ProbeCase(
        supplied="abc=def",
        peer="10.0.0.5",
        validate_incoming=False,
        echo_response=True,
        header_name="X-Correlation-ID",
    )
)
@example(
    case=_ProbeCase(
        supplied="abc/def",
        peer="10.0.0.5",
        validate_incoming=False,
        echo_response=True,
        header_name="X-Correlation-ID",
    )
)
@example(
    case=_ProbeCase(
        supplied="abc:def",
        peer="10.0.0.5",
        validate_incoming=False,
        echo_response=True,
        header_name="X-Correlation-ID",
    )
)
@example(
    case=_ProbeCase(
        supplied=None,
        peer="10.0.0.5",
        validate_incoming=True,
        echo_response=True,
        header_name="X-Correlation-ID",
    )
)
@pytest.mark.asyncio
async def test_http_request_identifier_obeys_contract(case: _ProbeCase) -> None:
    """Every request selects a contract identifier and echoes it correctly."""
    settings = case.settings()
    response, context_id = await _request_probe(settings, case)

    _assert_postcondition(case, settings, response, context_id)


@pytest.mark.asyncio
async def test_zero_cidr_negative_control_accepts_any_peer() -> None:
    """Negative control: trusting 0.0.0.0/0 accepts a formerly untrusted peer."""
    settings = CorrelationSettings(
        trusted_sources=("0.0.0.0/0",),
        validate_incoming_ids=True,
        echo_response_header=True,
    )
    response, context_id = await _request_probe(
        settings,
        _ProbeCase(
            supplied=_VALID_UUID,
            peer="203.0.113.9",
            validate_incoming=True,
            echo_response=True,
            header_name="X-Correlation-ID",
        ),
    )

    assert response.headers.get_list("X-Correlation-ID") == [_VALID_UUID], (
        "trusting 0.0.0.0/0 must make the untrusted assertion fail"
    )
    assert context_id == _VALID_UUID, (
        "trusting 0.0.0.0/0 must accept the supplied identifier"
    )

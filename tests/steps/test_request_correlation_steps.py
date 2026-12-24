"""Behavioural scenarios for the request-correlation header contract."""

import dataclasses as dc
import typing as typ

import httpx
import pytest
from pytest_bdd import given, parsers, scenario, then, when

from episodic.api import create_app
from episodic.request_correlation import (
    CORRELATION_ID_PATTERN,
    CorrelationSettings,
)
from tests.fixtures.authorization import DenyAllAuthorization
from tests.request_correlation_support import (
    TRUSTED_REMOTE_ADDRESS,
    UNTRUSTED_REMOTE_ADDRESS,
    build_correlation_dependencies,
)

if typ.TYPE_CHECKING:
    import asyncio

    from httpx._transports.asgi import _ASGIApp

    from episodic.api.authorization import AuthorizationPort

_FEATURE = "../features/request_correlation.feature"
_HEADER_NAME = "X-Correlation-ID"
_TRUSTED_SOURCES = ("10.0.0.0/8",)


@dc.dataclass(slots=True)
class CorrelationScenarioContext:
    """State shared across a request-correlation scenario."""

    runner: asyncio.Runner
    response: httpx.Response | None = None

    async def request(
        self,
        path: str,
        *,
        remote_address: tuple[str, int],
        supplied_identifier: str | None = None,
        authorization: AuthorizationPort | None = None,
    ) -> httpx.Response:
        """Issue one request against the in-process application."""
        dependencies = build_correlation_dependencies(
            settings=CorrelationSettings(trusted_sources=_TRUSTED_SOURCES),
            authorization=authorization,
        )
        transport = httpx.ASGITransport(
            app=typ.cast("_ASGIApp", create_app(dependencies)),
            client=remote_address,
        )
        headers = (
            {} if supplied_identifier is None else {_HEADER_NAME: supplied_identifier}
        )
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            return await client.get(path, headers=headers)

    def send(
        self,
        path: str,
        *,
        remote_address: tuple[str, int],
        supplied_identifier: str | None = None,
        authorization: AuthorizationPort | None = None,
    ) -> httpx.Response:
        """Issue a request and retain it as scenario evidence."""
        response = self.runner.run(
            self.request(
                path,
                remote_address=remote_address,
                supplied_identifier=supplied_identifier,
                authorization=authorization,
            )
        )
        self.response = response
        return response


@pytest.fixture
def context(
    _function_scoped_runner: asyncio.Runner,
) -> CorrelationScenarioContext:
    """Provide scenario state for one correlation example."""
    return CorrelationScenarioContext(_function_scoped_runner)


@scenario(_FEATURE, "A generated correlation identifier is echoed to the caller")
def test_generated_identifier_is_echoed() -> None:
    """Run the anonymous health-request scenario."""


@scenario(_FEATURE, "A trusted ingress may supply the correlation identifier")
def test_trusted_ingress_identifier_is_echoed() -> None:
    """Run the trusted-ingress scenario."""


@scenario(_FEATURE, "An untrusted client cannot choose the correlation identifier")
def test_untrusted_client_cannot_choose_identifier() -> None:
    """Run the untrusted-client scenario."""


@scenario(_FEATURE, "A hostile identifier from a trusted ingress is rejected")
def test_hostile_trusted_identifier_is_rejected() -> None:
    """Run the hostile-identifier scenario."""


@scenario(_FEATURE, "A denied request still carries the correlation identifier")
def test_denied_request_carries_identifier() -> None:
    """Run the unauthorized-request scenario."""


def _header_values(response: httpx.Response) -> list[str]:
    """Return every correlation header value on a response."""
    return response.headers.get_list(_HEADER_NAME)


def _single_header(response: httpx.Response) -> str:
    """Return the single correlation header value or fail."""
    values = _header_values(response)
    assert len(values) == 1, f"expected one correlation header, got {values!r}"
    return values[0]


@given("the HTTP service trusts correlation identifiers from the test ingress")
def service_trusts_test_ingress(context: CorrelationScenarioContext) -> None:
    """Background step: the scenario service is ready."""
    del context


@when("an anonymous client requests a health endpoint")
def anonymous_client_requests_health(
    context: CorrelationScenarioContext,
) -> None:
    """Request a health endpoint from an untrusted peer with no header."""
    context.send(
        "/health/live",
        remote_address=UNTRUSTED_REMOTE_ADDRESS,
    )


def _request_health_with_identifier(
    context: CorrelationScenarioContext,
    *,
    remote_address: tuple[str, int],
    identifier: str,
) -> None:
    """Request a health endpoint from *remote_address* with *identifier*."""
    context.send(
        "/health/live",
        remote_address=remote_address,
        supplied_identifier=identifier,
    )


@when(
    parsers.parse(
        "the ingress requests a health endpoint with correlation identifier"
        ' "{identifier}"'
    )
)
def ingress_requests_health_with_identifier(
    context: CorrelationScenarioContext,
    identifier: str,
) -> None:
    """Request a health endpoint from the trusted ingress with *identifier*."""
    _request_health_with_identifier(
        context,
        remote_address=TRUSTED_REMOTE_ADDRESS,
        identifier=identifier,
    )


@when(
    parsers.parse(
        "an untrusted client requests a health endpoint with correlation identifier"
        ' "{identifier}"'
    )
)
def untrusted_client_requests_health_with_identifier(
    context: CorrelationScenarioContext,
    identifier: str,
) -> None:
    """Request a health endpoint from an untrusted peer with *identifier*."""
    _request_health_with_identifier(
        context,
        remote_address=UNTRUSTED_REMOTE_ADDRESS,
        identifier=identifier,
    )


@when("an unauthorized client requests a protected endpoint")
def unauthorized_client_requests_protected_endpoint(
    context: CorrelationScenarioContext,
) -> None:
    """Request a protected endpoint with an authorization adapter that denies."""
    context.send(
        "/v1/series-profiles",
        remote_address=UNTRUSTED_REMOTE_ADDRESS,
        authorization=DenyAllAuthorization(),
    )


@then("the response carries a correlation header")
def response_carries_correlation_header(
    context: CorrelationScenarioContext,
) -> None:
    """Assert the response carries exactly one non-empty correlation header."""
    response = context.response
    assert response is not None, "a request must have been issued"
    value = _single_header(response)
    assert value.strip(), "the correlation header must not be blank"


@then("the correlation header value satisfies the identifier contract")
def correlation_header_satisfies_contract(
    context: CorrelationScenarioContext,
) -> None:
    """Assert the echoed identifier satisfies the hard contract."""
    response = context.response
    assert response is not None, "a request must have been issued"
    value = _single_header(response)
    assert CORRELATION_ID_PATTERN.fullmatch(value) is not None, (
        f"identifier {value!r} must satisfy the hard contract"
    )


def _compare_response_header(
    context: CorrelationScenarioContext,
    expected: str,
    *,
    should_equal: bool,
) -> None:
    """Assert the single response header matches or differs from *expected*."""
    response = context.response
    assert response is not None, "a request must have been issued"
    actual = _single_header(response)
    if should_equal:
        observed = _header_values(response)
        assert actual == expected, (
            f"expected correlation header {expected!r}, got {observed!r}"
        )
    else:
        assert actual != expected, "the caller-supplied identifier must not be echoed"


@then(parsers.parse('the response correlation header equals "{expected}"'))
def response_header_equals(
    context: CorrelationScenarioContext,
    expected: str,
) -> None:
    """Assert the response correlation header equals *expected*."""
    _compare_response_header(context, expected, should_equal=True)


@then(parsers.parse('the response correlation header does not equal "{unexpected}"'))
def response_header_does_not_equal(
    context: CorrelationScenarioContext,
    unexpected: str,
) -> None:
    """Assert the response correlation header differs from *unexpected*."""
    _compare_response_header(context, unexpected, should_equal=False)


@then(parsers.parse('the response correlation header does not contain "{needle}"'))
def response_header_does_not_contain(
    context: CorrelationScenarioContext,
    needle: str,
) -> None:
    """Assert the response correlation header excludes *needle*."""
    response = context.response
    assert response is not None, "a request must have been issued"
    assert needle not in _single_header(response), (
        "hostile logfmt content must never reach the response header"
    )


@then(parsers.parse("the response status is {status:d}"))
def response_status_is(
    context: CorrelationScenarioContext,
    status: int,
) -> None:
    """Assert the response status equals *status*."""
    response = context.response
    assert response is not None, "a request must have been issued"
    assert response.status_code == status, (
        f"expected HTTP {status}, got {response.status_code}: {response.text}"
    )

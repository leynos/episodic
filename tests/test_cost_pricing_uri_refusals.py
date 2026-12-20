"""Malformed pricing URIs become bounded refusals without raw parser text."""

import datetime as dt
import typing as typ

import httpx
import pytest

from episodic.cost.discovering_catalogue import BindingStatus
from episodic.cost.pricing_catalogue.http_fetcher import HttpPricingDocumentFetcher
from episodic.cost.pricing_discovery import Sla4OaiPricingSource
from episodic.cost.pricing_discovery_ports import (
    PricingDiscoveryRefusedError,
    PricingDocumentFetchRefusedError,
)
from episodic.cost.sla4oai_reference import Sla4OaiReferenceError, resolve_sla_uri
from tests.cost_pricing_refresh_test_support import MutableClock, make_policy
from tests.cost_pricing_refresher_support import (
    BOUND_SUBJECT,
    SECOND_SUBJECT,
    FakeLedger,
    RefresherOptions,
    ScriptedSource,
    build_refresher,
    make_binding,
    seeded_rng,
    write_cards,
)
from tests.test_cost_pricing_refusal_messages import (
    _POLICY,
    _assert_no_uri_disclosure,
    _catalogue_refusal,
    _fetcher,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import pathlib

    from episodic.cost.pricing_refresher import PricingDiscoveryRefresher

_BROKEN_REFERENCE = "https://[broken"
_INVALID_PORT_REFERENCE = "https://api.example:top-secret/plans.yaml"
_OPENAPI_INVALID_PORT = (
    b'{"openapi": "3.0.3", '
    b'"info": {"x-sla": "https://api.example:top-secret/plans.yaml"}}'
)
_OPENAPI_BROKEN_REFERENCE = (
    b'{"openapi": "3.0.3", "info": {"x-sla": "https://[broken"}}'
)


def test_malformed_reference_raises_typed_refusal() -> None:
    """A malformed reference is a typed refusal without its raw value."""
    with pytest.raises(Sla4OaiReferenceError) as exc_info:
        resolve_sla_uri("https://api.example/openapi.json", _BROKEN_REFERENCE)

    message = str(exc_info.value)
    assert "broken" not in message, f"refusal echoed the reference: {message}"
    _assert_no_uri_disclosure(message)


@pytest.mark.asyncio
async def test_invalid_port_refusal_omits_port_text() -> None:
    """A direct fetch refusal keeps origin_refused without the invalid port."""

    def handler(_: httpx.Request) -> httpx.Response:
        """Fail if the invalid-port request reaches the transport."""
        msg = "transport must not be called"
        raise AssertionError(msg)

    with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
        await _fetcher(handler).fetch(_INVALID_PORT_REFERENCE, policy=_POLICY)

    message = str(exc_info.value)
    assert exc_info.value.category == "origin_refused", (
        "an invalid port must keep the origin_refused category"
    )
    assert "top-secret" not in message, f"refusal echoed the port: {message}"
    _assert_no_uri_disclosure(message)


@pytest.mark.asyncio
async def test_invalid_idna_host_refusal_omits_parser_text() -> None:
    """An IDNA failure keeps origin_refused without raw parser exception text."""
    host = f"{'a' * 64}.example"
    uri = f"https://{host}/plans.yaml"

    def handler(_: httpx.Request) -> httpx.Response:
        """Fail if the invalid-host request reaches the transport."""
        msg = "transport must not be called"
        raise AssertionError(msg)

    with pytest.raises(PricingDocumentFetchRefusedError) as exc_info:
        await _fetcher(handler).fetch(uri, policy=_POLICY)

    message = str(exc_info.value)
    assert exc_info.value.category == "origin_refused", (
        "an invalid IDNA host must keep the origin_refused category"
    )
    assert message == "host cannot be IDNA-encoded.", (
        "the refusal must use the fixed IDNA diagnostic"
    )
    assert "label empty" not in message, "raw IDNA parser text must not leak"
    assert host not in message, "the refusal must not echo the host"
    _assert_no_uri_disclosure(message)


@pytest.mark.asyncio
async def test_catalogue_invalid_port_refusal_omits_port_text() -> None:
    """A catalogue refusal keeps origin_refused without the invalid port."""

    def handler(_: httpx.Request) -> httpx.Response:
        """Serve an OpenAPI document with an invalid x-sla port."""
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=_OPENAPI_INVALID_PORT,
        )

    error = await _catalogue_refusal(handler)
    message = str(error)
    assert error.category == "origin_refused", (
        "an invalid port must keep the origin_refused category"
    )
    assert "pedante" in message, "the refusal must still name the binding"
    assert "top-secret" not in message, f"refusal echoed the port: {message}"
    _assert_no_uri_disclosure(message)


def _malformed_reference_handler(
    requests: list[str],
) -> cabc.Callable[[httpx.Request], httpx.Response]:
    """Build a client handler recording requests and serving a broken x-sla."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve an OpenAPI document whose x-sla is malformed."""
        requests.append(str(request.url))
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=_OPENAPI_BROKEN_REFERENCE,
        )

    return handler


def _build_two_binding_refresher(
    directory: pathlib.Path,
    client: httpx.AsyncClient,
    *,
    clock: MutableClock,
    ledger: FakeLedger,
) -> tuple[PricingDiscoveryRefresher, ScriptedSource]:
    """Build a refresher with a broken-reference binding and a healthy sibling."""
    pedante = make_binding("pedante", BOUND_SUBJECT)
    chrono = make_binding("chrono", SECOND_SUBJECT)
    pedante_source = Sla4OaiPricingSource(
        pedante,
        HttpPricingDocumentFetcher(client=client),
    )
    chrono_source = ScriptedSource(chrono, clock=clock, amount=3)
    refresher = build_refresher(
        directory,
        ledger,
        options=RefresherOptions(
            bindings=(pedante, chrono),
            sources=(pedante_source, chrono_source),
            policy=make_policy(),
            clock=clock,
            rng=seeded_rng(7),
        ),
    )
    return refresher, chrono_source


async def _assert_first_pass_outcomes(
    refresher: PricingDiscoveryRefresher,
    chrono_source: ScriptedSource,
    ledger: FakeLedger,
    requests: list[str],
) -> dt.datetime:
    """Assert first-pass refusal scheduling, continued discovery, and archival."""
    pedante_state = refresher._states["pedante"]
    assert pedante_state.status is BindingStatus.REFUSED, (
        "a malformed reference must produce a refused binding"
    )
    assert pedante_state.refusal_category == "reference_refused", (
        "a malformed reference must use the reference_refused category"
    )
    assert pedante_state.refusal_detail == (
        "SLA reference resolved to a malformed URI."
    ), "the fixed reference diagnostic must reach binding state"
    retry_at = refresher._schedules["pedante"].next_attempt_at
    assert retry_at is not None, "the refused binding must schedule a retry"
    now = refresher._clock()
    assert retry_at == now + dt.timedelta(seconds=60.0), (
        "the refused binding must schedule its retry"
    )
    assert refresher._states["chrono"].status is BindingStatus.FRESH, (
        "the second binding must still be processed"
    )
    assert chrono_source.calls == 1, "the second binding must be discovered"
    resolved = await refresher._catalogue.resolve(SECOND_SUBJECT)
    assert resolved.rates["requests"].amount_minor == 3, (
        "the healthy binding must still serve its new revision"
    )
    with pytest.raises(PricingDiscoveryRefusedError) as refusal:
        await refresher._catalogue.resolve(BOUND_SUBJECT)
    assert refusal.value.category == "reference_refused", (
        "callers must see the reference_refused category"
    )
    assert "broken" not in str(refusal.value), "refusal echoed the reference"
    assert len(ledger.archived) == 2, "rate cards must still archive on the pass"
    assert len(requests) == 1, "the malformed reference binding fetches once"
    return retry_at


def _assert_retry_pass_outcomes(
    refresher: PricingDiscoveryRefresher,
    retry_at: dt.datetime,
    ledger: FakeLedger,
) -> None:
    """Assert a due retry reschedules the refusal and leaves archival idempotent."""
    later_retry = refresher._schedules["pedante"].next_attempt_at
    assert later_retry is not None, "a repeated refusal must schedule a retry"
    assert later_retry > retry_at, "a repeated refusal must reschedule the next retry"
    assert len(ledger.archived) == 2, "archival must stay idempotent"


@pytest.mark.asyncio
async def test_malformed_reference_schedules_refusal_and_keeps_pass_alive(
    tmp_path: pathlib.Path,
) -> None:
    """A malformed reference is scheduled as a refusal without aborting a pass."""
    write_cards(tmp_path)
    clock = MutableClock()
    ledger = FakeLedger()
    requests: list[str] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_malformed_reference_handler(requests)),
        follow_redirects=False,
    ) as client:
        refresher, chrono_source = _build_two_binding_refresher(
            tmp_path,
            client,
            clock=clock,
            ledger=ledger,
        )
        await refresher.run_pass()
        retry_at = await _assert_first_pass_outcomes(
            refresher,
            chrono_source,
            ledger,
            requests,
        )

        await refresher.run_pass()
        assert len(requests) == 1, "a pass inside the retry window must not retry"
        assert chrono_source.calls == 1, "the healthy binding is not due yet"
        assert len(ledger.archived) == 2, "archival must not duplicate cards"

        clock.now = retry_at
        await refresher.run_pass()
        assert len(requests) == 2, "the refused binding becomes due at retry_at"
        _assert_retry_pass_outcomes(refresher, retry_at, ledger)

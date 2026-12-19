"""Truth-table tests for the outbound fetch policy (OB-7)."""

import dataclasses as dc
import datetime as dt

import httpx
import pytest

from episodic.cost.pricing_catalogue.http_fetcher import HttpPricingDocumentFetcher
from episodic.cost.pricing_discovery import Sla4OaiPricingSource
from episodic.cost.pricing_discovery_ports import PricingDiscoveryRefusalError
from tests.cost_pricing_fetch_policy_support import (
    FetchCase,
    cases,
    handler,
    policy,
)
from tests.cost_pricing_refresher_support import BOUND_SUBJECT, make_binding

_NOW = dt.datetime(2026, 6, 4, tzinfo=dt.UTC)
_API = "https://api.example:443"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", cases(), ids=lambda case: case.label)
async def test_fetch_policy_truth_table(case: FetchCase) -> None:
    """Each fetch case yields its document or typed refusal without escape."""
    requests: list[str] = []
    transport = handler(case, requests)
    client = httpx.AsyncClient(transport=transport, follow_redirects=False)
    fetcher = HttpPricingDocumentFetcher(client=client, clock=lambda: _NOW)
    try:
        if case.error_type is not None:
            with pytest.raises(case.error_type) as exc_info:
                await fetcher.fetch(case.uri, policy=policy(case))
            assert exc_info.value.category == case.category, (
                "refusal category must match the table row"
            )
            assert exc_info.value.is_transient is case.is_transient, (
                "transience must match the table row"
            )
        else:
            document = await fetcher.fetch(case.uri, policy=policy(case))
            assert document.requested_uri == case.uri, (
                "requested URI must match the requested value"
            )
            assert document.retrieval_uri == case.expected_uri, (
                "retrieval URI must match the table row"
            )
    finally:
        await client.aclose()

    if case.expects_no_request:
        assert not requests, "the refused URI must never reach the transport"
    if case.forbidden_uri is not None:
        assert case.forbidden_uri not in requests, (
            f"{case.forbidden_uri} must never be requested"
        )
    if case.error_type is not None and not case.expects_body_read:
        assert not case.body_reads, "the body must not be read after refusal"
    if case.error_type is not None and case.expects_body_read:
        assert case.body_reads, "the case must have attempted to read the body"


@pytest.mark.asyncio
async def test_source_refuses_unsafe_reference_without_requesting_it() -> None:
    """An unsafe info.x-sla is permanent and never becomes a request."""
    requests: list[str] = []

    def unsafe_handler(request: httpx.Request) -> httpx.Response:
        """Serve an OpenAPI document whose x-sla cannot be resolved."""
        requests.append(str(request.url))
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            content=(b'{"openapi": "3.0.3", "info": {"x-sla": "https:evil/p"}}'),
        )

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(unsafe_handler),
        follow_redirects=False,
    )
    fetcher = HttpPricingDocumentFetcher(client=client, clock=lambda: _NOW)
    binding = dc.replace(
        make_binding("pedante", BOUND_SUBJECT),
        openapi_uri=f"{_API}/openapi.json",
        allowed_origins=frozenset({_API}),
    )
    try:
        with pytest.raises(PricingDiscoveryRefusalError) as exc_info:
            await Sla4OaiPricingSource(binding, fetcher).discover(timeout_seconds=5.0)
    finally:
        await client.aclose()

    assert exc_info.value.category == "reference_refused", (
        "an unsafe reference must be a reference refusal"
    )
    assert exc_info.value.retryable is False, "reference refusals are permanent"
    assert requests == ["https://api.example/openapi.json"], (
        "the refused reference must never be requested"
    )

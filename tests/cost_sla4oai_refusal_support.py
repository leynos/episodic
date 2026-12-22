"""Shared helpers for SLA4OAI refusal-message tests."""

import dataclasses as dc
import pathlib
import tempfile

import httpx
import pytest

from episodic.cost.pricing_catalogue.http_fetcher import HttpPricingDocumentFetcher
from episodic.cost.pricing_discovery import Sla4OaiPricingSource
from episodic.cost.pricing_discovery_ports import PricingDiscoveryRefusedError
from tests.cost_pricing_refresher_support import (
    BOUND_SUBJECT,
    FakeLedger,
    RefresherOptions,
    build_refresher,
    make_binding,
)

URI_WITH_QUERY_MARKER = "https://api.example/openapi.json?marker=top-secret"
PLANS_PREFIX = "context: {version: '0.10', type: plans}\nplans:\n  metered:\n"


def assert_no_uri_disclosure(text: str) -> None:
    """Assert refusal text carries neither the path, query, nor host."""
    for fragment in ("top-secret", "openapi.json", "api.example", "https://"):
        if fragment in text:
            msg = f"refusal disclosed {fragment!r}: {text}"
            raise AssertionError(msg)


def surface_document(
    value: object,
    *,
    section: str | None = None,
    plan_key: str = "metered",
) -> dict[str, object]:
    """Build a research document with *value* at one surface location."""
    plan = value if section is None else {section: value}
    return {
        "context": {"version": "0.10.0", "type": "plans"},
        "plans": {plan_key: plan},
    }


def plans_handler(plans_text: str) -> httpx.MockTransport:
    """Return a mock-transport handler serving OpenAPI and plans documents."""

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve the OpenAPI or plans document by path."""
        if request.url.path.endswith("openapi.json"):
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                content=b'{"openapi": "3.0.3", "info": {"x-sla": "plans.yaml"}}',
            )
        return httpx.Response(
            200,
            headers={"Content-Type": "application/yaml"},
            content=plans_text.encode("utf-8"),
        )

    return httpx.MockTransport(handler)


async def catalogue_refusal(plans_text: str) -> PricingDiscoveryRefusedError:
    """Return the refusal a catalogue binding reports for *plans_text*."""
    binding = dc.replace(
        make_binding("pedante", BOUND_SUBJECT),
        openapi_uri=URI_WITH_QUERY_MARKER,
        allowed_origins=frozenset({"https://api.example:443"}),
    )
    fetcher = HttpPricingDocumentFetcher(
        client=httpx.AsyncClient(
            transport=plans_handler(plans_text),
            follow_redirects=False,
        )
    )
    source = Sla4OaiPricingSource(binding, fetcher)
    with tempfile.TemporaryDirectory(prefix="episodic-sla-refusal-") as cards:
        refresher = build_refresher(
            pathlib.Path(cards),
            FakeLedger(),
            options=RefresherOptions(bindings=(binding,), sources=(source,)),
        )
        await refresher.run_pass()
        with pytest.raises(PricingDiscoveryRefusedError) as exc_info:
            await refresher._catalogue.resolve(BOUND_SUBJECT)
    return exc_info.value

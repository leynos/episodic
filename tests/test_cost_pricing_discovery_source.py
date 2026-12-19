"""Discovery source and refresher state-machine tests for metered plans."""

import asyncio
import typing as typ

import httpx
import pytest

from episodic.cost.discovering_catalogue import BindingStatus
from episodic.cost.pricing_catalogue.http_fetcher import HttpPricingDocumentFetcher
from episodic.cost.pricing_discovery import Sla4OaiPricingSource
from episodic.cost.pricing_discovery_ports import (
    FetchPolicy,
    PricingDiscoveryRefusalError,
    PricingDocument,
    PricingDocumentFetchError,
)
from episodic.cost.pricing_refresher import RefreshPolicy
from tests.cost_pricing_refresher_support import (
    BOUND_SUBJECT,
    NOW,
    FakeLedger,
    RefresherOptions,
    build_refresher,
    force_refresher_due,
    make_binding,
    write_cards,
)

if typ.TYPE_CHECKING:
    import pathlib

_PLANS = (
    "context: {version: '0.10', type: plans}\n"
    "pricing: {currency: USD}\n"
    "plans:\n"
    "  metered:\n"
    "    quotas:\n"
    "      /evaluate:\n"
    "        post:\n"
    "          requests:\n"
    "            - max: 0\n"
    "              cost: {overage: {overage: 1, cost: 0.01}}\n"
)
_OPENAPI = '{"openapi": "3.0.3", "info": {"x-sla": "plans.yaml"}}'


def _transport(
    *,
    openapi_status: int = 200,
    plans_status: int = 200,
    plans_text: str = _PLANS,
    openapi_body: str = _OPENAPI,
) -> tuple[httpx.MockTransport, list[str]]:
    """Build a mock transport serving the OpenAPI and plans documents."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve the OpenAPI or plans document by path."""
        seen.append(str(request.url))
        if request.url.path.endswith("openapi.json"):
            if openapi_status != 200:
                return httpx.Response(openapi_status)
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                content=openapi_body.encode("utf-8"),
            )
        if plans_status != 200:
            return httpx.Response(plans_status)
        return httpx.Response(
            200,
            headers={"Content-Type": "application/yaml"},
            content=plans_text.encode("utf-8"),
        )

    return httpx.MockTransport(handler), seen


def _source(transport: httpx.MockTransport) -> Sla4OaiPricingSource:
    """Build a discovery source over a mock-transport fetcher."""
    client = httpx.AsyncClient(transport=transport, follow_redirects=False)
    fetcher = HttpPricingDocumentFetcher(client=client, clock=lambda: NOW)
    binding = make_binding("pedante", BOUND_SUBJECT)
    return Sla4OaiPricingSource(binding, fetcher)


@pytest.mark.asyncio
async def test_source_discovers_a_metered_plan_from_relative_reference() -> None:
    """A relative info.x-sla resolves against the OpenAPI retrieval URI."""
    transport, seen = _transport()

    snapshot = await _source(transport).discover(timeout_seconds=5.0)

    assert snapshot.rates["requests"].amount_minor == 1, (
        "0.01 USD per request must be one minor unit"
    )
    assert snapshot.source_document is not None, "plans document must be stored"
    assert snapshot.source_document.content == _PLANS, "plans text must be verbatim"
    assert snapshot.source_metadata["openapi_uri"] == (
        "https://example.test/openapi.json"
    ), "configured OpenAPI URI must be recorded"
    assert snapshot.source_metadata["sla_uri"] == "https://example.test/plans.yaml", (
        "resolved reference before redirects must be recorded"
    )
    assert seen == [
        "https://example.test/openapi.json",
        "https://example.test/plans.yaml",
    ], "both documents must be requested in order"


@pytest.mark.asyncio
async def test_source_maps_unsupported_draft_to_a_permanent_refusal() -> None:
    """A 1.0.0 draft plans document becomes a non-retryable refusal."""
    draft = "sla: '1.0.0'\nplans: {}\n"
    transport, _ = _transport(plans_text=draft)

    with pytest.raises(PricingDiscoveryRefusalError) as exc_info:
        await _source(transport).discover(timeout_seconds=5.0)

    assert exc_info.value.category == "unsupported_dialect", (
        "a draft document must be refused as unsupported_dialect"
    )
    assert exc_info.value.retryable is False, "a dialect refusal is permanent"


@pytest.mark.asyncio
async def test_source_propagates_fetch_failures_unwrapped() -> None:
    """An HTTP 503 reaches the refresher as a transient fetch error."""
    transport, _ = _transport(openapi_status=503)

    with pytest.raises(PricingDocumentFetchError) as exc_info:
        await _source(transport).discover(timeout_seconds=5.0)

    assert exc_info.value.is_transient is True, "503 must be transient"


class _RaisingFetcher:
    """Fetcher that fails on any request, proving no HTTP call is made."""

    def __init__(
        self, error: Exception | None = None, result: PricingDocument | None = None
    ) -> None:
        """Configure the error or result returned by every fetch."""
        self.calls: list[str] = []
        self._error = error
        self._result = result

    async def fetch(self, uri: str, *, policy: FetchPolicy) -> PricingDocument:
        """Record the call and raise or return the configured outcome."""
        self.calls.append(uri)
        if self._error is not None:
            raise self._error
        assert self._result is not None, "expected a configured document"
        return self._result


@pytest.mark.asyncio
async def test_pass_with_no_bindings_makes_no_http_request(
    tmp_path: pathlib.Path,
) -> None:
    """With no bindings, the refresher never calls a fetcher."""
    write_cards(tmp_path)
    fetcher = _RaisingFetcher(error=AssertionError("transport must not be called"))
    refresher = build_refresher(
        tmp_path,
        FakeLedger(),
        options=RefresherOptions(bindings=(), sources=()),
    )
    del fetcher

    await refresher.run_pass()

    assert refresher._sources == {}, "no sources must be wired without bindings"


@pytest.mark.asyncio
async def test_success_marks_fresh_and_records_one_revision(
    tmp_path: pathlib.Path,
) -> None:
    """A successful discovery records the candidate and marks the binding fresh."""
    write_cards(tmp_path)
    transport, _ = _transport()
    source = _source(transport)
    ledger = FakeLedger()
    refresher = build_refresher(
        tmp_path,
        ledger,
        options=RefresherOptions(bindings=(source.binding,), sources=(source,)),
    )

    await refresher.run_pass()

    state = refresher._states["pedante"]
    assert state.status is BindingStatus.FRESH, "success must mark the binding fresh"
    assert state.last_success_at == NOW, "success time must come from the clock"
    assert len(ledger.recorded) == 1, "one revision must be recorded"
    resolved = await refresher._catalogue.resolve(BOUND_SUBJECT)
    assert resolved.rates["requests"].amount_minor == 1, (
        "the recorded revision must resolve"
    )


@pytest.mark.asyncio
async def test_transient_failure_keeps_stored_revision_and_marks_stale(
    tmp_path: pathlib.Path,
) -> None:
    """A 503 after a successful pass keeps the revision and marks stale."""
    write_cards(tmp_path)
    ok_transport, _ = _transport()
    source = _source(ok_transport)
    ledger = FakeLedger()
    refresher = build_refresher(
        tmp_path,
        ledger,
        options=RefresherOptions(bindings=(source.binding,), sources=(source,)),
    )
    await refresher.run_pass()
    stored = await refresher._catalogue.resolve(BOUND_SUBJECT)

    failing_transport, _ = _transport(openapi_status=503)
    refresher._sources["pedante"] = _source(failing_transport)
    force_refresher_due(refresher)
    await refresher.run_pass()

    state = refresher._states["pedante"]
    assert state.status is BindingStatus.STALE, "a transient failure must mark stale"
    assert len(ledger.recorded) == 1, "transient failures keep stored revisions"
    assert await refresher._catalogue.resolve(BOUND_SUBJECT) is stored, (
        "the stored revision must still resolve"
    )


@pytest.mark.asyncio
async def test_permanent_failure_refuses_the_binding_at_once(
    tmp_path: pathlib.Path,
) -> None:
    """Custom pricing refuses the binding immediately."""
    write_cards(tmp_path)
    custom = _PLANS.replace(
        "    quotas:\n",
        "    pricing: {custom: true, currency: USD}\n    quotas:\n",
    )
    transport, _ = _transport(plans_text=custom)
    source = _source(transport)
    ledger = FakeLedger()
    refresher = build_refresher(
        tmp_path,
        ledger,
        options=RefresherOptions(bindings=(source.binding,), sources=(source,)),
    )

    await refresher.run_pass()

    state = refresher._states["pedante"]
    assert state.status is BindingStatus.REFUSED, (
        "a permanent failure with no stored revision refuses at once"
    )
    assert state.refusal_category == "pricing_custom", (
        "the refusal category must be recorded"
    )
    assert state.refused_since == NOW, "refusal must be dated at the attempt"
    with pytest.raises(LookupError) as exc_info:
        await refresher._catalogue.resolve(BOUND_SUBJECT)
    assert "refused" in str(exc_info.value).lower(), (
        "resolution must report the refusal"
    )


@pytest.mark.asyncio
async def test_timeout_is_classified_as_transient(
    tmp_path: pathlib.Path,
) -> None:
    """A discovery that exceeds the deadline marks the binding stale."""
    write_cards(tmp_path)
    slow_entered = asyncio.Event()

    class _SlowSource:
        """Source whose discovery hangs until the deadline expires."""

        binding = make_binding("pedante", BOUND_SUBJECT)

        async def discover(self, *, timeout_seconds: float) -> typ.NoReturn:
            """Block forever so the refresher deadline fires."""
            del timeout_seconds
            slow_entered.set()
            await asyncio.Event().wait()
            msg = "unreachable"
            raise AssertionError(msg)

    source = _SlowSource()
    refresher = build_refresher(
        tmp_path,
        FakeLedger(),
        options=RefresherOptions(
            bindings=(source.binding,),
            sources=(typ.cast("Sla4OaiPricingSource", source),),
            policy=RefreshPolicy(discovery_timeout_seconds=0.05),
        ),
    )

    await refresher.run_pass()

    assert slow_entered.is_set(), "the slow source must have been entered"
    state = refresher._states["pedante"]
    assert state.status is BindingStatus.STALE, "a timeout must mark the binding stale"

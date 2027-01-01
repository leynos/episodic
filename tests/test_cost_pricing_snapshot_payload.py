"""Round-trip and integrity tests for embedded pricing snapshot payloads."""

import copy
import datetime as dt

import pytest

from episodic.cost.pricing_snapshot import (
    MeteredRate,
    PricedService,
    PricingSnapshot,
    SourceDocument,
    UsageUnit,
)
from episodic.cost.pricing_snapshot_payload import (
    pricing_snapshot_from_payload,
    pricing_snapshot_payload,
)
from episodic.cost.primitives import CurrencyCode, PricingSourceKind
from episodic.generation.draft_cost_payload import parse_draft_cost_payload
from tests.fixtures.cost import v1_pricing_snapshot


def test_payload_round_trips_rate_card_snapshot() -> None:
    """Encoding a snapshot and decoding it restores an equal immutable value."""
    snapshot = v1_pricing_snapshot()

    payload = pricing_snapshot_payload(snapshot)

    assert payload["content_hash"] == snapshot.content_hash, payload
    restored = pricing_snapshot_from_payload(copy.deepcopy(payload))
    assert restored == snapshot, restored


def test_payload_round_trips_sla_document() -> None:
    """A service-level agreement snapshot keeps its verbatim source document."""
    snapshot = PricingSnapshot(
        service_kind=PricedService.LLM,
        provider_name="openai",
        model="gpt-4o-mini",
        operation="chat_completions",
        source_kind=PricingSourceKind.SLA4OAI_PLAN,
        currency=CurrencyCode("USD"),
        rates={"input_tokens": MeteredRate.reduced(5, 1_000, UsageUnit.TOKEN)},
        retrieved_at=dt.datetime(2026, 5, 1, tzinfo=dt.UTC),
        effective_from=dt.datetime(2026, 5, 1, tzinfo=dt.UTC),
        source_document=SourceDocument(
            media_type="application/yaml",
            content="plan: enterprise\n",
        ),
    )

    restored = pricing_snapshot_from_payload(pricing_snapshot_payload(snapshot))

    assert restored == snapshot, restored


@pytest.mark.parametrize(
    "tamper",
    [
        pytest.param("rates", id="rate-change"),
        pytest.param("content_hash", id="hash-change"),
        pytest.param("drop-key", id="missing-key"),
        pytest.param("extra-key", id="extra-key"),
        pytest.param("rates-not-mapping", id="malformed-rates"),
        pytest.param("source-metadata-int", id="malformed-metadata"),
        pytest.param("instant-naive", id="naive-instant"),
        pytest.param("not-mapping", id="not-mapping"),
    ],
)
def test_payload_rejects_tampered_or_malformed_snapshot(tamper: str) -> None:
    """Tampered or malformed embedded snapshots decode to ``None``."""
    payload: object = pricing_snapshot_payload(v1_pricing_snapshot())
    match tamper:
        case "rates":
            assert isinstance(payload, dict), payload
            payload["rates"] = {
                "input_tokens": {
                    "amount_minor": 1,
                    "per_units": 1,
                    "unit": "token",
                }
            }
        case "content_hash":
            assert isinstance(payload, dict), payload
            payload["content_hash"] = "sha256:" + "0" * 64
        case "drop-key":
            assert isinstance(payload, dict), payload
            del payload["currency"]
        case "extra-key":
            assert isinstance(payload, dict), payload
            payload["unexpected"] = "value"
        case "rates-not-mapping":
            assert isinstance(payload, dict), payload
            payload["rates"] = []
        case "source-metadata-int":
            assert isinstance(payload, dict), payload
            payload["source_metadata"] = {"count": 1}
        case "instant-naive":
            assert isinstance(payload, dict), payload
            payload["retrieved_at"] = "2026-05-01T00:00:00"
        case _:
            payload = "not-a-mapping"

    assert pricing_snapshot_from_payload(payload) is None, payload


def test_parse_draft_cost_payload_keeps_valid_embedded_snapshot() -> None:
    """A draft payload with a valid embedded snapshot decodes it alongside usage."""
    snapshot = v1_pricing_snapshot()
    payload: dict[str, object] = {
        "model": "gpt-4o-mini",
        "provider_name": "openai",
        "provider_operation": "chat_completions",
        "provider_response_id": "resp-embedded-1",
        "finish_reason": "stop",
        "content_hash": "sha256:embedded",
        "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
        "pricing_snapshot": pricing_snapshot_payload(snapshot),
    }

    parsed = parse_draft_cost_payload(payload)

    assert parsed is not None, parsed
    assert parsed.pricing_snapshot == snapshot, parsed


def test_parse_draft_cost_payload_treats_legacy_event_as_snapshotless() -> None:
    """An event without a pricing_snapshot key is legacy and still decodable."""
    payload: dict[str, object] = {
        "model": "gpt-4o-mini",
        "provider_name": "openai",
        "provider_operation": "chat_completions",
        "provider_response_id": "resp-legacy-1",
        "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
    }

    parsed = parse_draft_cost_payload(payload)

    assert parsed is not None, parsed
    assert parsed.pricing_snapshot is None, parsed


@pytest.mark.parametrize(
    "corruption",
    ["tampered-hash", "wrong-subject", "not-a-mapping"],
)
def test_parse_draft_cost_payload_rejects_invalid_embedded_snapshot(
    corruption: str,
) -> None:
    """A present but invalid embedded snapshot makes the draft unledgered."""
    snapshot = v1_pricing_snapshot()
    embedded: object = pricing_snapshot_payload(snapshot)
    match corruption:
        case "tampered-hash":
            assert isinstance(embedded, dict), embedded
            embedded["content_hash"] = "sha256:" + "0" * 64
        case "wrong-subject":
            embedded = pricing_snapshot_payload(
                PricingSnapshot(
                    service_kind=PricedService.LLM,
                    provider_name="openai",
                    model="gpt-4.1",
                    operation="chat_completions",
                    source_kind=PricingSourceKind.PROVIDER_RATE_CARD,
                    currency=CurrencyCode("USD"),
                    rates={"input_tokens": MeteredRate.reduced(1, 1, UsageUnit.TOKEN)},
                    retrieved_at=dt.datetime(2026, 5, 1, tzinfo=dt.UTC),
                )
            )
        case _:
            embedded = "not-a-mapping"
    payload: dict[str, object] = {
        "model": "gpt-4o-mini",
        "provider_name": "openai",
        "provider_operation": "chat_completions",
        "provider_response_id": "resp-corrupt-1",
        "usage": {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30},
        "pricing_snapshot": embedded,
    }

    assert parse_draft_cost_payload(payload) is None, payload

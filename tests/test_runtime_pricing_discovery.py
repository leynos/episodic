"""End-to-end pricing runtime archival and resolution against py-pglite."""

import asyncio
import os
import typing as typ

import pytest
import sqlalchemy as sa

from episodic.api.pricing_runtime import (
    PricingRuntimeDependencies,
    _build_pricing_runtime,
)
from episodic.api.runtime_config import RuntimeConfig
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.pricing_snapshot import PricedService, PricingSubject
from episodic.cost.storage.models import PricingSnapshotRecord
from episodic.generation import GenerationSourceLimits
from episodic.observability import NoopTracer, NoopValueMetrics

if typ.TYPE_CHECKING:
    import pathlib

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_CARD = "\n".join((
    "schema_version: 1",
    "service_kind: llm",
    "provider_name: openai",
    "model: gpt-4o-mini",
    "operation: chat_completions",
    "source_kind: provider_rate_card",
    "currency: USD",
    "rates:",
    "  input_tokens: {amount_minor: 15, per_units: 1000000, unit: token}",
    'retrieved_at: "2026-06-01T00:00:00Z"',
    'effective_from: "2026-06-01T00:00:00Z"',
    "",
))
_SECOND_CARD = _CARD.replace("openai", "anthropic").replace(
    "gpt-4o-mini",
    "claude-haiku",
)
_SUBJECT = PricingSubject(
    service_kind=PricedService.LLM,
    provider_name="openai",
    model="gpt-4o-mini",
    operation="chat_completions",
)


def _config(tmp_path: pathlib.Path, cards: pathlib.Path) -> RuntimeConfig:
    """Build runtime configuration pointing at the temporary card directory."""
    return RuntimeConfig(
        database_url="postgresql+psycopg://unused",
        source_intake_object_store_root=tmp_path,
        llm_base_url=None,
        llm_api_key=None,
        draft_model="draft-model",
        pricing_snapshot_directory=cards,
        authorization_bearer_token=os.environ["API_AUTHORIZATION_BEARER_TOKEN"],
        authorization_principal_id=os.environ["API_AUTHORIZATION_PRINCIPAL_ID"],
        generation_source_limits=GenerationSourceLimits(),
    )


@pytest.fixture(autouse=True)
def _configure_authorization(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide runtime authorization settings for configuration construction."""
    monkeypatch.setenv("API_AUTHORIZATION_BEARER_TOKEN", "runtime-test-token")
    monkeypatch.setenv("API_AUTHORIZATION_PRINCIPAL_ID", "runtime-test-principal")


@pytest.mark.asyncio
async def test_startup_archives_every_card_once_across_restarts(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """A first pass stores every card; a second start stores nothing new."""
    cards = tmp_path / "cards"
    cards.mkdir()
    (cards / "openai.yaml").write_text(_CARD, encoding="utf-8")
    (cards / "anthropic.yaml").write_text(_SECOND_CARD, encoding="utf-8")
    config = _config(tmp_path, cards)
    expected_hashes = {
        snapshot.content_hash
        for snapshot in FilePricingCatalogue(cards).loaded_snapshots()
    }

    first = _build_pricing_runtime(
        config,
        PricingRuntimeDependencies(
            session_factory, NoopValueMetrics(), NoopTracer(), autostart=False
        ),
    )
    await first.refresher.run_pass()
    async with session_factory() as session:
        first_hashes = set(
            (await session.execute(sa.select(PricingSnapshotRecord.content_hash)))
            .scalars()
            .all()
        )
    assert first_hashes == expected_hashes, (
        "the first startup must archive every loaded rate card"
    )

    second = _build_pricing_runtime(
        config,
        PricingRuntimeDependencies(
            session_factory, NoopValueMetrics(), NoopTracer(), autostart=False
        ),
    )
    await second.refresher.run_pass()
    async with session_factory() as session:
        count = await session.scalar(
            sa.select(sa.func.count()).select_from(PricingSnapshotRecord)
        )
    assert count == len(expected_hashes), (
        "the second startup must not duplicate archived rows"
    )


@pytest.mark.asyncio
async def test_resolution_inside_open_unit_of_work_is_bounded(
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: pathlib.Path,
) -> None:
    """Resolving a stored rate card inside a caller's unit of work is pure."""
    cards = tmp_path / "cards"
    cards.mkdir()
    (cards / "openai.yaml").write_text(_CARD, encoding="utf-8")
    runtime = _build_pricing_runtime(
        _config(tmp_path, cards),
        PricingRuntimeDependencies(
            session_factory, NoopValueMetrics(), NoopTracer(), autostart=False
        ),
    )
    await runtime.refresher.run_pass()

    opened = 0

    def counting_session_factory() -> AsyncSession:
        """Count each session opened by the caller unit of work."""
        nonlocal opened
        opened += 1
        return session_factory()

    async with SqlAlchemyUnitOfWork(counting_session_factory):
        entered = opened
        async with asyncio.timeout(5):
            snapshot = await runtime.catalogue.resolve(_SUBJECT)
        during = opened - entered

    assert entered == 1, "entering the unit of work must open one session"
    assert during == 0, "rate-card resolution must not open another session"
    assert snapshot.provider_name == "openai", (
        "the rate card must resolve inside the unit of work"
    )
    assert "input_tokens" in snapshot.rates, (
        "the resolved rate must include input tokens"
    )

"""Unit tests for generation-run offer sweeping and capacity telemetry."""

import dataclasses as dc
import typing as typ
import uuid

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.generation.episode_run_commands import (
    RunOfferRegistry,
    RunOfferSweeper,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.generation.episode_run_commands import UnitOfWorkFactory


class _Metrics:
    """Record counters and scalar values for sweep assertions."""

    def __init__(self) -> None:
        """Initialize empty counter and value lists."""
        self.counters: list[tuple[str, dict[str, str]]] = []
        self.values: list[tuple[str, float, dict[str, str]]] = []

    def increment_counter(
        self,
        name: str,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Record one counter and its labels."""
        self.counters.append((name, dict(labels)))

    def observe_latency_ms(
        self,
        name: str,
        value: float,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Accept latency observations outside this test's scope."""
        del name, value, labels

    def observe_value(
        self,
        name: str,
        value: float,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Record one scalar observation and its labels."""
        self.values.append((name, float(value), dict(labels)))


@dc.dataclass(frozen=True, slots=True)
class _RunView:
    """Minimal persisted-run view the sweeper reads."""

    status: GenerationRunStatus


@dc.dataclass(slots=True)
class _FakeGenerationRuns:
    """Serve generated run statuses to the sweeper."""

    statuses: dict[uuid.UUID, GenerationRunStatus]

    async def get_run(self, run_id: uuid.UUID) -> _RunView | None:
        """Return the configured run status, or no run."""
        status = self.statuses.get(run_id)
        return None if status is None else _RunView(status=status)


class _FakeUnitOfWork:
    """Unit of work exposing only the generation-run reads the sweeper uses."""

    def __init__(self, statuses: dict[uuid.UUID, GenerationRunStatus]) -> None:
        """Bind the fake repository to the supplied statuses."""
        self.generation_runs = _FakeGenerationRuns(statuses)

    async def __aenter__(self) -> _FakeUnitOfWork:
        """Enter the fake unit of work."""
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Leave the fake unit of work."""
        del exc_info


def _factory(
    statuses: dict[uuid.UUID, GenerationRunStatus],
) -> cabc.Callable[[], _FakeUnitOfWork]:
    """Return a unit-of-work factory over the supplied statuses."""
    return lambda: _FakeUnitOfWork(statuses)


def _sweeper(
    registry: RunOfferRegistry,
    statuses: dict[uuid.UUID, GenerationRunStatus],
    metrics: _Metrics,
) -> RunOfferSweeper:
    """Build a sweeper over the fake repository."""
    return RunOfferSweeper(
        typ.cast("UnitOfWorkFactory", _factory(statuses)),
        registry,
        metrics,
    )


@pytest.mark.asyncio
async def test_registry_reports_capacity_and_sweep_order() -> None:
    """A bounded registry exposes its cap and forward sweep order."""
    registry = RunOfferRegistry(max_entries=1)
    first, second = uuid.uuid4(), uuid.uuid4()

    assert await registry.claim(first), "the first claim must succeed"
    assert not registry.over_capacity(), "one entry is within the cap"
    assert await registry.claim(second), "a distinct run must be claimable"
    assert registry.over_capacity(), "two entries must exceed a cap of one"
    assert registry.next_sweep(1) == (first,), "the sweep must start at the front"

    registry.release(first)
    assert not registry.over_capacity(), "a release must return within the cap"
    assert await registry.claim(first), "a released run must be claimable again"


@pytest.mark.asyncio
async def test_registry_sweeps_forward_past_pending_entries() -> None:
    """Repeated sweeps advance through the registry instead of rechecking a prefix."""
    registry = RunOfferRegistry(max_entries=1)
    first, second, third = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    for run_id in (first, second, third):
        assert await registry.claim(run_id), f"claim {run_id} must succeed"

    assert registry.next_sweep(2) == (first, second), "first sweep starts at the front"
    assert registry.next_sweep(2) == (third, first), (
        "the next sweep must resume after the previous batch"
    )


@pytest.mark.asyncio
async def test_sweep_reaches_a_claimed_entry_after_a_pending_prefix() -> None:
    """A pending prefix cannot hide a later claimed entry from pruning."""
    registry = RunOfferRegistry(max_entries=1)
    run_ids = tuple(uuid.uuid4() for _ in range(65))
    for run_id in run_ids:
        assert await registry.claim(run_id), f"claim {run_id} must succeed"
    statuses = dict.fromkeys(run_ids[:64], GenerationRunStatus.PENDING)
    statuses[run_ids[64]] = GenerationRunStatus.RUNNING
    metrics = _Metrics()
    sweeper = _sweeper(registry, statuses, metrics)

    await sweeper.prune_if_due()
    assert not await registry.claim(run_ids[64]), (
        "the first sweep must examine only the pending prefix"
    )

    await sweeper.prune_if_due()
    assert await registry.claim(run_ids[64]), (
        "the second sweep must reach the claimed entry"
    )
    assert not await registry.claim(run_ids[0]), "pending offers must be retained"


@pytest.mark.asyncio
async def test_sweep_reports_capacity_and_pruned_reasons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sweep reports pressure, pending depth, and fixed prune reasons."""
    warnings: list[tuple[str, tuple[object, ...]]] = []

    def record_warning(
        _logger: object,
        template: str,
        *args: object,
    ) -> None:
        """Record one structured warning."""
        warnings.append((template, args))

    monkeypatch.setattr(
        "episodic.generation.run_offers.log_warning",
        record_warning,
    )
    registry = RunOfferRegistry(max_entries=1)
    claimed, pending = uuid.uuid4(), uuid.uuid4()
    assert await registry.claim(claimed), "the claimed run must be registered"
    assert await registry.claim(pending), "the pending run must be registered"
    statuses = {
        claimed: GenerationRunStatus.SUCCEEDED,
        pending: GenerationRunStatus.PENDING,
    }
    metrics = _Metrics()
    sweeper = _sweeper(registry, statuses, metrics)

    await sweeper.prune_if_due()

    assert ("generation_run_offer_registry_size", 2.0, {}) in metrics.values, (
        metrics.values
    )
    assert ("generation_run_offer_sweep_pending", 1.0, {}) in metrics.values, (
        metrics.values
    )
    assert (
        "generation_run_offer_pruned_total",
        {"reason": "run_not_pending"},
    ) in metrics.counters, metrics.counters
    assert any(
        "offer_registry_over_capacity" in template for template, _ in warnings
    ), warnings


@pytest.mark.asyncio
async def test_sweep_reports_recovery_in_the_same_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sweep that frees capacity logs recovery immediately."""
    infos: list[str] = []

    def record_info(
        _logger: object,
        template: str,
        *args: object,
    ) -> None:
        """Record one structured info event."""
        infos.append(template)

    monkeypatch.setattr(
        "episodic.generation.run_offers.log_info",
        record_info,
    )
    registry = RunOfferRegistry(max_entries=1)
    claimed, pending = uuid.uuid4(), uuid.uuid4()
    assert await registry.claim(claimed), "the claimed run must be registered"
    assert await registry.claim(pending), "the pending run must be registered"
    statuses = {
        claimed: GenerationRunStatus.SUCCEEDED,
        pending: GenerationRunStatus.PENDING,
    }
    metrics = _Metrics()
    sweeper = _sweeper(registry, statuses, metrics)

    await sweeper.prune_if_due()

    assert not registry.over_capacity(), "the sweep must free capacity"
    assert any("offer_registry_recovered" in template for template in infos), infos
    assert ("generation_run_offer_registry_size", 1.0, {}) in metrics.values, (
        metrics.values
    )

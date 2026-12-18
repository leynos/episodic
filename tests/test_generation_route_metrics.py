"""Route metric labels for the generation-run REST surface.

The tests drive the real app and assert exact operation and outcome labels for
episode collection, episode creation, checkpoint submission, and a concealed
episode, including the negative case where a create must not emit the
collection label.
"""

import dataclasses as dc
import typing as typ

import httpx
import pytest

from episodic.api import create_app
from tests.fixtures.api import build_api_dependencies
from tests.fixtures.episode_regeneration import seed_regenerable_episode
from tests.fixtures.episode_regeneration_api import post_episode_run
from tests.fixtures.generation_run_api import (
    HeaderPrincipalAuthorization,
    RecordingLauncher,
)
from tests.fixtures.generation_run_checkpoint_api import submit_checkpoint
from tests.test_generation_run_checkpoint_api import _seed_checkpoint, _seed_run

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from httpx._transports.asgi import _ASGIApp
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from episodic.generation.launcher import GenerationRunLauncher

_TOTAL = "generation_api_request_total"
_LATENCY = "generation_api_request_latency_ms"
_SELECTION_TOTAL = "http.request_correlation.selections"
_SELECTION_LABELS = {
    "outcome": "missing",
    "trust": "not_evaluated",
    "header": "X-Correlation-ID",
}
_HEADERS = {"Authorization": "Bearer principal-a"}


class _RecordingMetrics:
    """Capture bounded route observations for assertion."""

    def __init__(self) -> None:
        """Initialize empty counter and latency observation lists."""
        self.counters: list[tuple[str, dict[str, str]]] = []
        self.latencies: list[tuple[str, float, dict[str, str]]] = []

    def increment_counter(
        self,
        name: str,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Record one bounded counter increment."""
        self.counters.append((name, dict(labels)))

    def observe_latency_ms(
        self,
        name: str,
        value: float,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Record one bounded latency observation."""
        self.latencies.append((name, value, dict(labels)))


def _client(
    session_factory: async_sessionmaker[AsyncSession],
    metrics: _RecordingMetrics,
    *,
    launcher: GenerationRunLauncher | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.AsyncClient:
    """Build an ASGI client with recording metrics and the test authorization."""
    dependencies = dc.replace(
        build_api_dependencies(session_factory),
        authorization=HeaderPrincipalAuthorization(),
        launcher=launcher,
        metrics=metrics,
    )
    transport = httpx.ASGITransport(app=typ.cast("_ASGIApp", create_app(dependencies)))
    return httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers=dict(_HEADERS if headers is None else headers),
    )


def _assert_observations(
    metrics: _RecordingMetrics,
    operation: str,
    *,
    for_operation: str | None = None,
) -> None:
    """Assert exactly one counter and latency observation for ``operation``."""
    labels = {"operation": operation, "outcome": "success"}
    assert metrics.counters == [
        (_SELECTION_TOTAL, _SELECTION_LABELS),
        (_TOTAL, labels),
    ], metrics.counters
    assert len(metrics.latencies) == 1, metrics.latencies
    name, _, observed = metrics.latencies[0]
    assert name == _LATENCY, metrics.latencies
    assert observed == labels, metrics.latencies
    if for_operation is not None:
        forbidden = {"operation": for_operation, "outcome": "success"}
        assert all(
            observed_labels != forbidden for _, observed_labels in metrics.counters
        ), metrics.counters


@dc.dataclass(frozen=True, slots=True)
class _EpisodeRouteCase:
    """One successful episode route and the metric labels it must emit."""

    method: str
    expected_status: int
    operation: str
    forbidden: str


_EPISODE_ROUTE_CASES = (
    pytest.param(
        _EpisodeRouteCase(
            "GET",
            200,
            "generation_run.episode_collection",
            "generation_run.episode_create",
        ),
        id="collection",
    ),
    pytest.param(
        _EpisodeRouteCase(
            "POST",
            202,
            "generation_run.episode_create",
            "generation_run.episode_collection",
        ),
        id="create",
    ),
)


@pytest.mark.parametrize("case", _EPISODE_ROUTE_CASES)
@pytest.mark.asyncio
async def test_episode_route_success_records_its_operation(
    session_factory: async_sessionmaker[AsyncSession],
    case: _EpisodeRouteCase,
) -> None:
    """An episode route records its own label and never the sibling label."""
    seeded = await seed_regenerable_episode(session_factory)
    metrics = _RecordingMetrics()
    async with _client(
        session_factory, metrics, launcher=RecordingLauncher()
    ) as client:
        if case.method == "GET":
            response = await client.get(
                f"/v1/episodes/{seeded.episode_id}/generation-runs"
            )
        else:
            response = await post_episode_run(client, seeded.episode_id)

    assert response.status_code == case.expected_status, response.text
    _assert_observations(
        metrics,
        case.operation,
        for_operation=case.forbidden,
    )


@pytest.mark.asyncio
async def test_checkpoint_success_records_its_operation(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The checkpoint POST records the checkpoint submission label."""
    run_id = await _seed_run(session_factory)
    checkpoint_id = await _seed_checkpoint(session_factory, run_id)
    metrics = _RecordingMetrics()
    async with _client(session_factory, metrics) as client:
        response = await submit_checkpoint(client, run_id, checkpoint_id)

    assert response.status_code == 200, response.text
    _assert_observations(metrics, "generation_run.checkpoint.submit")


@pytest.mark.asyncio
async def test_episode_collection_not_found_records_rejected(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A concealed episode records the rejected outcome, not success."""
    seeded = await seed_regenerable_episode(session_factory)
    metrics = _RecordingMetrics()
    async with _client(
        session_factory,
        metrics,
        headers={"Authorization": "Bearer principal-b"},
    ) as client:
        response = await client.get(f"/v1/episodes/{seeded.episode_id}/generation-runs")

    assert response.status_code == 404, response.text
    labels = {
        "operation": "generation_run.episode_collection",
        "outcome": "rejected",
    }
    assert metrics.counters == [
        (_SELECTION_TOTAL, _SELECTION_LABELS),
        (_TOTAL, labels),
    ], metrics.counters
    assert metrics.latencies == [(_LATENCY, metrics.latencies[0][1], labels)], (
        metrics.latencies
    )

"""Service-and-recording-metrics harness for recovery sweep tests."""

import dataclasses as dc
import typing as typ
import uuid

from episodic.canonical.domain import GenerationEvent
from episodic.canonical.generation_run_liveness_ports import RunObservationPage
from episodic.canonical.generation_run_ports import event_seq
from episodic.generation.run_recovery import RunRecoveryService
from episodic.generation.run_recovery_report import RecoveryMode
from tests.canonical_storage._generation_run_support import NOW
from tests.generation_run_recovery_service_support import (
    FakeGenerationRunStore,
    FakeUnitOfWork,
    RecordingCostRecorder,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

RUN_A = uuid.UUID("00000000-0000-0000-0000-00000000000a")
RUN_B = uuid.UUID("00000000-0000-0000-0000-00000000000b")
RUN_C = uuid.UUID("00000000-0000-0000-0000-00000000000c")


class RecordingMetrics:
    """Metrics sink recording counters and scalar observations."""

    def __init__(self) -> None:
        """Initialize empty counter and scalar observation lists."""
        self.counters: list[tuple[str, dict[str, str]]] = []
        self.values: list[tuple[str, float, dict[str, str]]] = []

    def increment_counter(
        self,
        name: str,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Capture one counter increment."""
        self.counters.append((name, dict(labels)))

    def observe_latency_ms(  # ruff: ignore[no-self-use] - metrics protocol fixes this instance method.
        self,
        name: str,
        value: float,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Ignore latency observations."""
        _ = (name, value, labels)

    def observe_value(
        self,
        name: str,
        value: float,
        *,
        labels: cabc.Mapping[str, str],
    ) -> None:
        """Capture one scalar observation."""
        self.values.append((name, value, dict(labels)))


def draft_event(
    run_id: uuid.UUID,
    *,
    include_provider: bool = True,
    seq: int = 1,
) -> GenerationEvent:
    """Build one ``draft.generated`` event for a reclaimed run."""
    payload: dict[str, object] = {
        "model": "gpt-4o-mini",
        "provider_response_id": "resp-1",
        "finish_reason": "stop",
        "content_hash": "sha256:abc",
        "usage": {
            "input_tokens": 10,
            "output_tokens": 20,
            "total_tokens": 30,
        },
    }
    if include_provider:
        payload["provider_name"] = "openai"
        payload["provider_operation"] = "chat_completions"
    return GenerationEvent(
        id=uuid.uuid7(),
        generation_run_id=run_id,
        seq=event_seq(seq),
        kind="draft.generated",
        payload=payload,
        created_at=NOW,
        occurred_at=NOW,
    )


class ServiceHarness:
    """Bundle a service under test with its recording collaborators."""

    # pylint: disable-next=too-many-arguments  # Explicit test harness options.
    def __init__(  # ruff: ignore[too-many-arguments] - explicit test harness options.
        self,
        *,
        pages: list[RunObservationPage],
        store: FakeGenerationRunStore,
        cost_recorder: RecordingCostRecorder | None = None,
        alert_port: RecordingAlertPort | None = None,
        metrics: RecordingMetrics | None = None,
        mode: RecoveryMode = RecoveryMode.RECLAIM,
        max_reclaim: int = 20,
        page_size: int = 500,
        page_ceiling: int = 200,
        owner: str | None = None,
    ) -> None:
        """Wire the fake store and recording collaborators into a service."""
        self.store = store
        self.liveness = ScriptedLiveness(pages=pages)
        self.cost_recorder = (
            RecordingCostRecorder() if cost_recorder is None else cost_recorder
        )
        self.alert_port = RecordingAlertPort() if alert_port is None else alert_port
        self.metrics = RecordingMetrics() if metrics is None else metrics
        self.service = RunRecoveryService(
            liveness=self.liveness,
            uow_factory=typ.cast(
                "cabc.Callable[[], CanonicalUnitOfWork]",
                lambda: FakeUnitOfWork(store),
            ),
            clock=lambda: NOW,
            metrics=self.metrics,
            cost_recorder_factory=lambda _uow: self.cost_recorder,
            alert_port=self.alert_port,
            mode=mode,
            max_reclaim=max_reclaim,
            page_size=page_size,
            page_ceiling=page_ceiling,
            owner=owner,
        )


def page(*observations: object) -> RunObservationPage:
    """Wrap observations into one page at the test database instant."""
    return RunObservationPage(
        observations=tuple(typ.cast("typ.Any", item) for item in observations),
        database_now=NOW,
    )


@dc.dataclass(slots=True)
class ScriptedLiveness:
    """Liveness port yielding scripted observation pages."""

    pages: list[RunObservationPage]
    page_sizes: list[int] = dc.field(default_factory=list)
    closed: bool = False

    def observe_non_terminal_runs(
        self,
        *,
        page_size: int,
    ) -> cabc.AsyncIterator[RunObservationPage]:
        """Yield the scripted pages and mark closure when done."""
        self.page_sizes.append(page_size)

        async def pages() -> cabc.AsyncIterator[RunObservationPage]:  # ruff: ignore[unused-async] - async generator protocol.
            """Yield each scripted page and mark the iterator closed on exit."""
            try:
                for item in self.pages:
                    yield item
            finally:
                self.closed = True

        return pages()


@dc.dataclass(slots=True)
class RecordingAlertPort:
    """Alert port capturing published reports and optionally raising."""

    published: list[object] = dc.field(default_factory=list)
    error: Exception | None = None
    on_publish: cabc.Callable[[object], None] | None = None

    async def publish(self, report: object) -> None:
        """Capture one report, run the observer hook, and optionally raise."""
        self.published.append(report)
        if self.on_publish is not None:
            self.on_publish(report)
        if self.error is not None:
            raise self.error

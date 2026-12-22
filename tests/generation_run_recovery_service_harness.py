"""Service-and-recording-metrics harness for recovery sweep tests."""

import asyncio
import dataclasses as dc
import typing as typ
import uuid

from episodic.alerting.ports import (
    DeliveryReceipt,
    FindingSnapshot,
    HeartbeatCheck,
    HeartbeatToken,
)
from episodic.canonical.domain import GenerationEvent
from episodic.canonical.generation_run_liveness_ports import RunObservationPage
from episodic.canonical.generation_run_ports import event_seq
from episodic.generation.run_recovery import RunRecoveryService
from episodic.generation.run_recovery_coordinator import RecoverySweepCoordinator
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


class ServiceHarnessOptions(typ.TypedDict, total=False):
    """Optional collaborators and service settings for :class:`ServiceHarness`."""

    cost_recorder: RecordingCostRecorder | None
    alert_port: RecordingAlertPort | None
    heartbeat_port: RecordingHeartbeatPort | None
    metrics: RecordingMetrics | None
    mode: RecoveryMode
    max_reclaim: int
    page_size: int
    page_ceiling: int
    owner: str | None
    alert_provider: str
    alert_scope: str
    heartbeat_schedule: str
    heartbeat_start_timeout_seconds: float
    alert_phase_timeout_seconds: float


class ServiceHarness:
    """Bundle a service under test with its recording collaborators."""

    def __init__(
        self,
        *,
        pages: list[RunObservationPage],
        store: FakeGenerationRunStore,
        **options: typ.Unpack[ServiceHarnessOptions],
    ) -> None:
        """Wire the fake store and recording collaborators into a service."""
        self.store = store
        self.liveness = ScriptedLiveness(pages=pages)
        cost_recorder = options.get("cost_recorder")
        self.cost_recorder = (
            RecordingCostRecorder() if cost_recorder is None else cost_recorder
        )
        alert_port = options.get("alert_port")
        self.alert_port = RecordingAlertPort() if alert_port is None else alert_port
        heartbeat_port = options.get("heartbeat_port")
        self.heartbeat_port = (
            RecordingHeartbeatPort() if heartbeat_port is None else heartbeat_port
        )
        metrics = options.get("metrics")
        self.metrics = RecordingMetrics() if metrics is None else metrics
        engine = RunRecoveryService(
            liveness=self.liveness,
            uow_factory=typ.cast(
                "cabc.Callable[[], CanonicalUnitOfWork]",
                lambda: FakeUnitOfWork(store),
            ),
            clock=lambda: NOW,
            cost_recorder_factory=lambda _uow: self.cost_recorder,
            mode=options.get("mode", RecoveryMode.RECLAIM),
            max_reclaim=options.get("max_reclaim", 20),
            page_size=options.get("page_size", 500),
            page_ceiling=options.get("page_ceiling", 200),
            owner=options.get("owner"),
        )
        self.service = RecoverySweepCoordinator(
            service=engine,
            alert_port=self.alert_port,
            heartbeat_port=self.heartbeat_port,
            metrics=self.metrics,
            alert_provider=options.get("alert_provider", "log"),
            alert_scope=options.get("alert_scope", "production"),
            heartbeat_schedule=options.get("heartbeat_schedule", "*/5 * * * *"),
            heartbeat_start_timeout_seconds=options.get(
                "heartbeat_start_timeout_seconds", 5.0
            ),
            alert_phase_timeout_seconds=options.get(
                "alert_phase_timeout_seconds", 20.0
            ),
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
    error: Exception | None = None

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
                if self.error is not None:
                    raise self.error
                for item in self.pages:
                    yield item
            finally:
                self.closed = True

        return pages()


@dc.dataclass(slots=True)
class RecordingAlertPort:
    """Alert port capturing published snapshots and optionally failing."""

    published: list[FindingSnapshot] = dc.field(default_factory=list)
    error: Exception | None = None
    receipt: DeliveryReceipt | None = None
    on_publish: cabc.Callable[[FindingSnapshot], None] | None = None
    provider: str = "log"
    delay_seconds: float = 0.0

    async def publish(self, snapshot: FindingSnapshot) -> DeliveryReceipt:
        """Capture one snapshot, run the observer hook, and return a receipt."""
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        self.published.append(snapshot)
        if self.on_publish is not None:
            self.on_publish(snapshot)
        if self.error is not None:
            raise self.error
        if self.receipt is not None:
            return self.receipt
        return DeliveryReceipt(provider=self.provider, delivered=True)


@dc.dataclass(slots=True)
class RecordingHeartbeatPort:
    """Heartbeat port recording check-ins and optionally failing."""

    begins: list[HeartbeatCheck] = dc.field(default_factory=list)
    finishes: list[tuple[HeartbeatToken, bool]] = dc.field(default_factory=list)
    begin_error: Exception | None = None
    finish_error: Exception | None = None
    begin_receipt: DeliveryReceipt | None = None
    finish_receipt: DeliveryReceipt | None = None
    provider: str = "log"
    delay_seconds: float = 0.0

    async def begin(self, check: HeartbeatCheck) -> HeartbeatToken:
        """Record the start check-in and return a token or raise."""
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        self.begins.append(check)
        if self.begin_error is not None:
            raise self.begin_error
        receipt = (
            self.begin_receipt
            if self.begin_receipt is not None
            else DeliveryReceipt(provider=self.provider, delivered=True)
        )
        return HeartbeatToken(
            name=check.name,
            scope=check.scope,
            check_in_id=uuid.uuid7(),
            begin_receipt=receipt,
        )

    async def finish(
        self,
        token: HeartbeatToken,
        *,
        succeeded: bool,
    ) -> DeliveryReceipt:
        """Record the finish check-in and return a receipt or raise."""
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        self.finishes.append((token, succeeded))
        if self.finish_error is not None:
            raise self.finish_error
        if self.finish_receipt is not None:
            return self.finish_receipt
        return DeliveryReceipt(provider=self.provider, delivered=True)

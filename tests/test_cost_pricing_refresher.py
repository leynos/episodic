"""Background refresher tests: archival, views, supervision, and locking."""

import asyncio
import datetime as dt
import typing as typ

import pytest

from episodic.cost.discovering_catalogue import BindingStatus
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.pricing_discovery_ports import (
    PricingDocumentFetchTransientError,
    PricingLedgerUnavailableError,
    StoredRevision,
)
from episodic.cost.pricing_refresher import PricingDiscoveryRefresher, RefreshPolicy
from episodic.logging import LoggerHandle
from tests.cost_pricing_refresh_test_support import capture_refresher_logs
from tests.cost_pricing_refresher_support import (
    BOUND_SUBJECT,
    NOW,
    SECOND_SUBJECT,
    FakeLedger,
    RefresherOptions,
    ScriptedSource,
    build_refresher,
    force_refresher_due,
    make_binding,
    make_snapshot,
    write_cards,
)
from tests.generation_run_launcher_observation_support import RecordingMetrics

if typ.TYPE_CHECKING:
    import pathlib

    from episodic.cost.pricing_discovery_observation import (
        RefreshOutcomeObservation,
        RefreshPassObservation,
    )


class _FakeObserver:
    """Capture refresher observations without emitting metrics or logs."""

    def __init__(self) -> None:
        """Start with empty observation collections."""
        self.outcomes: list[tuple[str, BindingStatus, int]] = []
        self.passes: list[RefreshPassObservation] = []
        self.crashes = 0

    def record_outcome(self, record: RefreshOutcomeObservation) -> None:
        """Capture one binding outcome observation."""
        self.outcomes.append((
            record.binding_name,
            record.updated.status,
            record.retry_attempt,
        ))

    def record_pass(self, record: RefreshPassObservation) -> frozenset[str]:
        """Capture one pass observation and request no staleness alerts."""
        self.passes.append(record)
        return frozenset()

    def record_crash(self) -> None:
        """Count one crashed pass observation."""
        self.crashes += 1


class _FakeArchiver:
    """Count archival delegations without touching the ledger."""

    def __init__(self) -> None:
        """Start with no archival calls."""
        self.calls = 0

    async def archive_loaded(self) -> None:
        """Record one archival delegation."""
        self.calls += 1


@pytest.mark.asyncio
async def test_pass_archives_each_card_once(tmp_path: pathlib.Path) -> None:
    """Every loaded rate card is archived; later passes store nothing new."""
    write_cards(tmp_path)
    ledger = FakeLedger()
    metrics = RecordingMetrics()
    refresher = build_refresher(
        tmp_path, ledger, options=RefresherOptions(metrics=metrics)
    )

    await refresher.run_pass()
    await refresher.run_pass()

    assert len(ledger.archived) == 2, "both rate cards must be archived"
    assert len({snapshot.content_hash for snapshot in ledger.archived}) == 2, (
        "each rate card must be archived once"
    )
    heartbeats = [
        observation
        for observation in metrics.observations
        if observation.name == "pricing_discovery_pass_total"
    ]
    assert [observation.labels for observation in heartbeats] == [
        {"outcome": "completed"},
        {"outcome": "completed"},
    ], "each pass must emit one completed heartbeat"


@pytest.mark.asyncio
async def test_stored_revisions_are_installed_before_resolution(
    tmp_path: pathlib.Path,
) -> None:
    """A restarting process serves stored revisions without any fetch."""
    write_cards(tmp_path)
    stored = StoredRevision(
        snapshot=make_snapshot(BOUND_SUBJECT, amount=1),
        recorded_at=dt.datetime(2026, 6, 1, tzinfo=dt.UTC),
    )
    ledger = FakeLedger({BOUND_SUBJECT: (stored,)})
    binding = make_binding("pedante", BOUND_SUBJECT)
    refresher = build_refresher(
        tmp_path, ledger, options=RefresherOptions(bindings=(binding,))
    )

    await refresher.run_pass()
    resolved = await refresher._catalogue.resolve(BOUND_SUBJECT)
    await refresher.run_pass()

    assert resolved is stored.snapshot, "stored revision must resolve before any fetch"
    assert ledger.revision_calls == [BOUND_SUBJECT, BOUND_SUBJECT], (
        "every pass must read the full revision set so late commits stay visible"
    )


@pytest.mark.asyncio
async def test_ledger_calls_never_overlap(tmp_path: pathlib.Path) -> None:
    """At most one ledger call is open at any instant."""
    write_cards(tmp_path)
    ledger = FakeLedger()
    bindings = (
        make_binding("pedante", BOUND_SUBJECT),
        make_binding("chrono", SECOND_SUBJECT),
    )
    refresher = build_refresher(
        tmp_path, ledger, options=RefresherOptions(bindings=bindings)
    )

    await refresher.run_pass()

    assert ledger.max_open_calls == 1, "ledger calls must remain serialized"


@pytest.mark.asyncio
async def test_archive_failure_is_counted_and_retried(
    tmp_path: pathlib.Path,
) -> None:
    """A per-snapshot archive failure is logged, counted, and retried later."""
    write_cards(tmp_path)
    ledger = FakeLedger()
    catalogue = FilePricingCatalogue(tmp_path, now=lambda: NOW)
    failing_hash = catalogue.loaded_snapshots()[0].content_hash
    ledger.fail_archive.add(failing_hash)
    metrics = RecordingMetrics()
    refresher = build_refresher(
        tmp_path, ledger, options=RefresherOptions(metrics=metrics)
    )

    await refresher.run_pass()
    failures = [
        observation
        for observation in metrics.observations
        if observation.name == "pricing_snapshot_archive_failures_total"
    ]
    assert len(failures) == 1, "one archive failure must be counted"
    assert len(ledger.archived) == 1, "the other card must still archive"

    ledger.fail_archive.clear()
    await refresher.run_pass()

    assert len(ledger.archived) == 2, "the failed card must retry on the next pass"
    assert {snapshot.content_hash for snapshot in ledger.archived} == {
        snapshot.content_hash for snapshot in catalogue.loaded_snapshots()
    }, "every loaded card must be archived after retry"


@pytest.mark.asyncio
async def test_lock_timeout_stops_archival_without_counting_a_failure(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient ledger timeout is logged, retried next pass, and not counted."""
    logs = capture_refresher_logs(monkeypatch)
    write_cards(tmp_path)
    ledger = FakeLedger()
    ledger.archive_error = PricingLedgerUnavailableError("lock timeout")
    metrics = RecordingMetrics()
    refresher = build_refresher(
        tmp_path, ledger, options=RefresherOptions(metrics=metrics)
    )

    await refresher.run_pass()
    failures = [
        observation
        for observation in metrics.observations
        if observation.name == "pricing_snapshot_archive_failures_total"
    ]
    assert failures == [], "a ledger timeout must not count as a snapshot failure"
    assert any(
        "deferred 2 rate-card archive(s)" in message for message in logs.warnings
    ), "the pass must log how many snapshot archives were deferred"

    ledger.archive_error = None
    await refresher.run_pass()
    assert len(ledger.archived) == 2, "the retry after the timeout must archive both"


@pytest.mark.asyncio
async def test_crashed_pass_is_counted_and_retried(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unexpected pass crash is logged, counted, and followed by a pass."""
    write_cards(tmp_path)
    metrics = RecordingMetrics()
    refresher = build_refresher(
        tmp_path, FakeLedger(), options=RefresherOptions(metrics=metrics)
    )
    delays: list[float] = []
    attempts = 0

    async def recording_sleep(delay: float) -> None:  # ruff: ignore[unused-async]  # Injected awaitable sleeper.
        """Record each sleep and stop after the configured passes."""
        nonlocal attempts
        delays.append(delay)
        if len(delays) >= 3:
            raise asyncio.CancelledError

    async def crashing_pass() -> None:
        """Crash on the first call, then complete normally."""
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            msg = "boom"
            raise RuntimeError(msg)
        await PricingDiscoveryRefresher.run_pass(refresher)

    refresher._sleep = recording_sleep
    monkeypatch.setattr(refresher, "run_pass", crashing_pass)
    with pytest.raises(asyncio.CancelledError):
        await refresher.run_forever()

    outcomes = [
        observation.labels["outcome"]
        for observation in metrics.observations
        if observation.name == "pricing_discovery_pass_total"
    ]
    assert outcomes == ["crashed", "completed"], (
        "a crash must be counted before the next completed pass"
    )
    assert delays[1] == pytest.approx(15.0), "a crash must use the crash backoff"
    assert delays[2] == pytest.approx(3600.0), (
        "a completed pass must use the refresh interval"
    )


@pytest.mark.asyncio
async def test_task_ending_abnormally_logs_an_error(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The done-callback logs at error level for a non-cancelled task end."""
    from episodic.cost import pricing_refresher as refresher_module

    records: list[tuple[str, object]] = []

    class _Logger:
        """Capture error records from the logging port."""

        def error(
            self,
            message: str,
            /,
            *,
            exc_info: object | None = None,
            stack_info: bool = False,
        ) -> None:
            """Record one error message and its keyword arguments."""
            del stack_info
            records.append((message, exc_info))

        def log(
            self,
            level: object,
            message: str,
            /,
            *,
            exc_info: object | None = None,
            stack_info: bool = False,
        ) -> None:
            """Record one message emitted through the fallback entry point."""
            del level, stack_info
            records.append((message, exc_info))

    monkeypatch.setattr(refresher_module, "logger", LoggerHandle(_Logger()))
    refresher = build_refresher(tmp_path, FakeLedger())

    async def failing_loop() -> None:  # ruff: ignore[unused-async]  # Replaces the awaited refresher loop.
        """Raise an unexpected failure from the refresher task."""
        msg = "loop failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(refresher, "run_forever", failing_loop)
    task = refresher.start()
    with pytest.raises(RuntimeError, match="loop failed"):
        await task
    await asyncio.sleep(0)

    assert any("refresher task" in message for message, _ in records), (
        "the done-callback must log the task failure"
    )
    assert any(exc_info is not None for _, exc_info in records), (
        "the done-callback must log the failure's exception"
    )


def test_policy_rejects_non_positive_timings() -> None:
    """The refresh interval and crash backoff must be positive."""
    with pytest.raises(ValueError, match="refresh_interval_seconds"):
        RefreshPolicy(refresh_interval_seconds=0)
    with pytest.raises(ValueError, match="crash_backoff_seconds"):
        RefreshPolicy(crash_backoff_seconds=0)


@pytest.mark.asyncio
async def test_refresher_delegates_observation_and_archival(
    tmp_path: pathlib.Path,
) -> None:
    """Scheduling transitions go through injected observer and archiver."""
    binding = make_binding("pedante", BOUND_SUBJECT)
    source = ScriptedSource(binding, clock=lambda: NOW)
    observer = _FakeObserver()
    archiver = _FakeArchiver()
    refresher = build_refresher(
        tmp_path,
        FakeLedger(),
        options=RefresherOptions(
            bindings=(binding,),
            sources=(source,),
            observer=observer,
            archiver=archiver,
        ),
    )

    await refresher.run_pass()

    assert archiver.calls == 1, "each pass must delegate rate-card archival"
    assert len(observer.passes) == 1, "each pass must be observed once"
    assert observer.outcomes == [("pedante", BindingStatus.FRESH, 0)], (
        "the observer must see the fresh transition"
    )

    source.failures.append(
        PricingDocumentFetchTransientError("unavailable", category="http_transient")
    )
    force_refresher_due(refresher)
    await refresher.run_pass()

    assert archiver.calls == 2, "the failing pass must still delegate archival"
    assert observer.outcomes[-1] == ("pedante", BindingStatus.STALE, 1), (
        "the observer must see the stale transition with its attempt count"
    )

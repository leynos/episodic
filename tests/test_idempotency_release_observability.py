"""Observability tests for claim-release persistence and recording."""

import typing as typ

import pytest

from episodic.api import idempotency_release as idempotency_release_module
from episodic.api.idempotency_release import (
    ClaimRelease,
    ClaimReleaseObserver,
    ClaimReleaseOutcome,
)
from episodic.api.source_idempotency import (
    IdempotencyPolicy,
    IdempotentExecution,
    IdempotentResponse,
    _idempotent_response,
)
from episodic.logging import get_logger
from tests.fixtures.recording_metrics import RecordingMetrics
from tests.idempotency_test_support import (
    InMemoryIdempotencyStore,
    InMemoryUnitOfWork,
    acquire,
)
from tests.log_record_support import (
    RecordCollector,
    collect_log_records,
    wait_for_message,
)

if typ.TYPE_CHECKING:
    import uuid

    from episodic.api.types import UowFactory


async def _raise_release_failure(  # ruff: ignore[unused-async] - raises before any await.
    uow_factory: object,
    record_id: uuid.UUID,
) -> None:
    """Fail the release write with a message that must never be logged."""
    _ = (uow_factory, record_id)
    msg = "release failed release-secret"
    raise RuntimeError(msg)


async def _raise_work_failure() -> IdempotentResponse:  # ruff: ignore[unused-async] - raises before any await.
    """Raise a work error that must survive the release failure."""
    msg = "work failed work-secret"
    raise ValueError(msg)


def _assert_release_failure_observed(
    metrics: RecordingMetrics,
    records: RecordCollector,
    record_id: uuid.UUID,
) -> None:
    """Assert the failure counter, event fields, ERROR level, and redaction."""
    assert (
        "source_intake_idempotency_release_total",
        {"operation": "upload.create", "reason": "release_failed"},
    ) in metrics.counters, metrics.counters
    failure_messages = wait_for_message(
        records,
        "source_intake_idempotency_claim_release_failed",
        timeout_seconds=5.0,
    )
    assert failure_messages, records.messages
    matching = [
        (index, message)
        for index, message in enumerate(records.messages)
        if "source_intake_idempotency_claim_release_failed" in message
        and "operation=upload.create" in message
        and f"record_id={record_id}" in message
        and "reason=failed" in message
        and "outcome=release_failed" in message
        and "error_type=RuntimeError" in message
    ]
    assert matching, failure_messages
    assert all(records.levels[index].upper() == "ERROR" for index, _ in matching), (
        records.levels
    )
    observed = repr(records.records)
    assert "release-secret" not in observed, observed
    assert "work-secret" not in observed, observed
    assert "Traceback" not in observed, observed


@pytest.mark.asyncio
async def test_release_failure_is_observed_and_original_error_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed claim release is observed and the work error still propagates."""
    store = InMemoryIdempotencyStore()
    outcome = await acquire(store, body_hash="body-a", key="release-failure-key")
    metrics = RecordingMetrics()
    logger_name = "episodic.api.idempotency_release.release_failure_test"
    monkeypatch.setattr(
        idempotency_release_module,
        "logger",
        get_logger(logger_name),
    )
    monkeypatch.setattr(
        idempotency_release_module,
        "_fail_record",
        _raise_release_failure,
    )

    factory = typ.cast("UowFactory", lambda: InMemoryUnitOfWork(store))
    with (
        collect_log_records(logger_name) as records,
        pytest.raises(ValueError, match="work failed"),
    ):
        await _idempotent_response(
            factory,
            outcome,
            _raise_work_failure,
            IdempotentExecution(
                IdempotencyPolicy(),
                ClaimReleaseObserver(metrics, "upload.create"),
            ),
        )

    _assert_release_failure_observed(metrics, records, outcome.record_id)


class _RecordingObserver:
    """Record claim-release observations for assertions."""

    def __init__(self) -> None:
        """Start with no recorded observations."""
        self.calls: list[tuple[uuid.UUID, str, ClaimReleaseOutcome]] = []

    def observe(
        self,
        record_id: uuid.UUID,
        *,
        reason: str,
        release: ClaimRelease,
    ) -> None:
        """Keep one observation with its outcome."""
        self.calls.append((record_id, reason, release.outcome))


@pytest.mark.asyncio
async def test_failed_release_without_recorder_is_still_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A route that injects no recorder still logs a failed release."""
    store = InMemoryIdempotencyStore()
    outcome = await acquire(store, body_hash="body-a", key="no-recorder-key")
    logger_name = "episodic.api.idempotency_release.no_recorder_test"
    monkeypatch.setattr(
        idempotency_release_module,
        "logger",
        get_logger(logger_name),
    )
    monkeypatch.setattr(
        idempotency_release_module,
        "_fail_record",
        _raise_release_failure,
    )
    factory = typ.cast("UowFactory", lambda: InMemoryUnitOfWork(store))

    with (
        collect_log_records(logger_name) as records,
        pytest.raises(ValueError, match="work failed"),
    ):
        await _idempotent_response(
            factory,
            outcome,
            _raise_work_failure,
            IdempotentExecution(IdempotencyPolicy()),
        )

    messages = wait_for_message(
        records,
        "source_intake_idempotency_claim_release_failed",
        timeout_seconds=5.0,
    )
    assert any(
        "operation=unknown" in message and "error_type=RuntimeError" in message
        for message in messages
    ), messages


@pytest.mark.asyncio
async def test_injected_recorder_receives_release_outcomes() -> None:
    """An injected recorder observes a failed work release directly."""
    store = InMemoryIdempotencyStore()
    outcome = await acquire(store, body_hash="body-a", key="recorder-double-key")
    observer = _RecordingObserver()
    factory = typ.cast("UowFactory", lambda: InMemoryUnitOfWork(store))

    with pytest.raises(ValueError, match="work failed"):
        await _idempotent_response(
            factory,
            outcome,
            _raise_work_failure,
            IdempotentExecution(IdempotencyPolicy(), observer),
        )

    assert observer.calls == [
        (outcome.record_id, "failed", ClaimReleaseOutcome.RELEASED)
    ], observer.calls

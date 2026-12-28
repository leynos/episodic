"""Command tests for ``alert-test`` and failed alert delivery."""

import asyncio
import datetime as dt
import json
import typing as typ

import pytest

from episodic.canonical.domain import GenerationRunStatus
from episodic.canonical.storage import SqlAlchemyUnitOfWork
from episodic.maintenance import run_recovery_execution
from episodic.maintenance.run_recovery import main
from episodic.maintenance.run_recovery_alerting import AlertPorts
from episodic.maintenance.run_recovery_requests import AlertTestRequest
from episodic.maintenance.run_recovery_settings import AlertSettings
from tests.canonical_storage._generation_run_lease_support import (
    claim_run,
    create_runs,
)
from tests.canonical_storage._generation_run_support import make_generation_run
from tests.generation_run_recovery_service_harness import (
    RecordingAlertPort,
    RecordingHeartbeatPort,
)
from tests.log_record_support import preserve_logging_levels
from tests.sentry_loopback_support import sentry_server

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_BASE_ENV: dict[str, str] = {
    "DATABASE_URL": "postgresql://unused:unused@127.0.0.1:1/unused",
    "EPISODIC_LOG_LEVEL": "ERROR",
}
_ALERT_ENV: dict[str, str] = {
    "EPISODIC_LOG_LEVEL": "ERROR",
    "EPISODIC_ALERT_PROVIDER": "sentry",
    "EPISODIC_ALERT_ENVIRONMENT": "staging",
    "GENERATION_RUN_RECOVERY_SCHEDULE": "*/10 * * * *",
}


@pytest.fixture(autouse=True)
def _restore_logging_levels() -> cabc.Iterator[None]:
    """Restore process-wide logging levels after each in-process command."""
    with preserve_logging_levels():
        yield


def _parse_stdout(capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    """Assert standard output is one JSON line and decode it."""
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1, lines
    return typ.cast("dict[str, object]", json.loads(lines[0]))


def test_alert_test_log_provider_needs_no_database(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The log provider runs the delivery test without database settings."""
    exit_code = main(
        ["alert-test"],
        environ={"EPISODIC_ALERT_PROVIDER": "log", "EPISODIC_LOG_LEVEL": "ERROR"},
    )
    result = _parse_stdout(capsys)
    assert exit_code == 0, (exit_code, result)
    assert result["outcome"] == "completed", result
    assert result["provider"] == "log", result
    assert result["heartbeat"] is True, result
    assert result["delivered"] is True, result
    receipts = typ.cast("dict[str, dict[str, object]]", result["receipts"])
    assert set(receipts) == {
        "heartbeat_begin",
        "heartbeat_finish",
        "findings",
    }, receipts
    for receipt in receipts.values():
        assert receipt["delivered"] is True, receipt
        assert receipt["provider"] == "log", receipt


def test_alert_test_sentry_loopback_sends_complete_heartbeat_and_occurrence(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A loopback Sentry receives start, envelope, and ok check-in."""
    with sentry_server() as (dsn, requests):
        exit_code = main(
            ["alert-test"],
            environ={**_ALERT_ENV, "SENTRY_DSN": dsn},
        )
    result = _parse_stdout(capsys)
    assert exit_code == 0, (exit_code, result)
    assert result["outcome"] == "completed", result
    assert result["provider"] == "sentry", result
    assert result["heartbeat"] is True, result
    assert result["delivered"] is True, result
    assert len(requests) == 3, requests
    begin, envelope, finish = requests
    assert begin.path == ("/api/7/cron/generation-run-recovery-test/public-key/"), (
        begin.path
    )
    assert begin.query_value("status") == "in_progress", begin.query
    assert begin.query_value("environment") == "staging", begin.query
    check_in_id = begin.query_value("check_in_id")
    assert check_in_id is not None, begin.query
    monitor = json.loads(begin.body)
    assert monitor["monitor_config"]["schedule"] == {
        "type": "crontab",
        "value": "*/10 * * * *",
    }, monitor
    assert monitor["monitor_config"]["checkin_margin"] == 2, monitor
    assert monitor["monitor_config"]["max_runtime"] == 5, monitor
    assert envelope.path == "/api/7/envelope/", envelope.path
    assert b"alerting.delivery_test" in envelope.body, envelope.body
    assert finish.path == begin.path, finish.path
    assert finish.query_value("status") == "ok", finish.query
    assert finish.query_value("check_in_id") == check_in_id, finish.query


def test_alert_test_sentry_failure_exits_three(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A Sentry refusing requests still prints receipts and exits 3."""
    with sentry_server(status=503) as (dsn, requests):
        exit_code = main(
            ["alert-test"],
            environ={**_ALERT_ENV, "SENTRY_DSN": dsn},
        )
    result = _parse_stdout(capsys)
    assert exit_code == 3, (exit_code, result)
    assert result["outcome"] == "alerting_failed", result
    assert result["delivered"] is False, result
    receipts = typ.cast("dict[str, dict[str, object]]", result["receipts"])
    assert receipts["findings"]["failure"] == "http_503", receipts
    assert receipts["heartbeat_begin"]["failure"] == "http_503", receipts
    assert len(requests) == 6, len(requests)


def test_alert_test_invalid_settings_exit_two(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Unknown providers and missing DSNs fail settings validation with 2."""
    for env in (
        {"EPISODIC_ALERT_PROVIDER": "pagerduty", "EPISODIC_LOG_LEVEL": "ERROR"},
        {"EPISODIC_ALERT_PROVIDER": "sentry", "EPISODIC_LOG_LEVEL": "ERROR"},
    ):
        exit_code = main(["alert-test"], environ=env)
        result = _parse_stdout(capsys)
        assert exit_code == 2, (env, exit_code, result)
        assert result["error_type"] == "RecoverySettingsError", result


def test_sweep_with_unreachable_provider_exits_three_and_reclaims(
    session_factory: async_sessionmaker[AsyncSession],
    _function_scoped_runner: asyncio.Runner,  # ruff: ignore[pytest-fixture-parameter-without-value] - pytest fixture runner.
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A sweep whose Sentry delivery fails still reclaims and exits 3."""
    run = make_generation_run()
    _function_scoped_runner.run(create_runs(session_factory, [run]))
    _function_scoped_runner.run(
        claim_run(
            session_factory,
            run.id,
            lease_expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1),
        )
    )
    with sentry_server(status=503) as (dsn, requests):
        exit_code = main(
            ["sweep"],
            environ={
                **_BASE_ENV,
                **_ALERT_ENV,
                "SENTRY_DSN": dsn,
            },
            session_factory=session_factory,
        )
    report = _parse_stdout(capsys)
    assert exit_code == 3, (exit_code, report)
    assert report["outcome"] == "completed", report
    assert report["reclaimed"] == 1, report
    assert report["alerting"] == {
        "provider": "sentry",
        "delivered": False,
        "heartbeat": False,
    }, report["alerting"]
    assert len(requests) == 6, len(requests)

    async def _load() -> tuple[GenerationRunStatus, list[str]]:
        """Read the run's status and event kinds."""
        async with SqlAlchemyUnitOfWork(session_factory) as uow:
            stored = await uow.generation_runs.get_run(run.id)
            events = await uow.generation_runs.list_events(run.id)
        assert stored is not None, stored
        return stored.status, [event.kind for event in events]

    status, kinds = _function_scoped_runner.run(_load())
    assert status is GenerationRunStatus.FAILED, status
    assert kinds.count("run.failed") == 1, kinds


@pytest.mark.asyncio
async def test_execute_alert_test_applies_context_timeout_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RunContext timeouts bound the alert-test path before adapters settle."""
    alert_ports = AlertPorts(
        alert_port=RecordingAlertPort(provider="sentry", delay_seconds=1.0),
        heartbeat_port=RecordingHeartbeatPort(provider="sentry", delay_seconds=1.0),
    )
    monkeypatch.setattr(
        run_recovery_execution,
        "build_alert_ports",
        lambda _settings: alert_ports,
    )
    context = run_recovery_execution.RunContext(
        settings=AlertSettings(
            log_level="ERROR",
            alert_provider="sentry",
            alert_environment="staging",
            recovery_schedule="*/10 * * * *",
        ),
        heartbeat_start_timeout_seconds=0.01,
        alert_phase_timeout_seconds=0.02,
    )
    output, exit_code = await asyncio.wait_for(
        run_recovery_execution.execute_request(AlertTestRequest(), context=context),
        timeout=1.0,
    )
    assert exit_code == 3, exit_code
    assert output["outcome"] == "alerting_failed", output
    receipts = typ.cast("dict[str, dict[str, object]]", output["receipts"])
    assert receipts["heartbeat_begin"]["failure"] == "timeout", receipts
    assert receipts["findings"]["failure"] == "timeout", receipts

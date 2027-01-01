"""Bounded, exception-isolating adapter calls for recovery alerting.

Both the sweep and ``alert-test`` use these helpers so every adapter failure,
whether a returned receipt, an exception, or a timeout, has one representation.
"""

import asyncio
import dataclasses as dc
import datetime as dt
import typing as typ

from episodic.alerting.ports import (
    DeliveryReceipt,
    FindingSnapshot,
    HeartbeatCheck,
    HeartbeatPort,
    HeartbeatToken,
    OperationalAlertPort,
)
from episodic.logging import log_event

if typ.TYPE_CHECKING:
    import collections.abc as cabc

HEARTBEAT_MONITOR_NAME = "generation-run-recovery"
HEARTBEAT_TEST_MONITOR_NAME = "generation-run-recovery-test"
HEARTBEAT_GRACE_PERIOD = dt.timedelta(minutes=2)
HEARTBEAT_MAX_RUNTIME = dt.timedelta(minutes=5)
HEARTBEAT_START_TIMEOUT_SECONDS = 5.0
HEARTBEAT_FINISH_TIMEOUT_SECONDS = 10.0
ALERT_PHASE_TIMEOUT_SECONDS = 20.0


@dc.dataclass(frozen=True, slots=True)
class HeartbeatStart:
    """Outcome of the start check-in and the token used to finish it.

    Attributes
    ----------
    token : HeartbeatToken | None
        Token returned by the adapter, or ``None`` when the start failed.
    receipt : DeliveryReceipt
        Receipt for the start check-in, including local failures.
    """

    token: HeartbeatToken | None
    receipt: DeliveryReceipt


@dc.dataclass(frozen=True, slots=True)
class PhasePorts:
    """Alerting ports and delivery settings shared by one alert phase.

    Attributes
    ----------
    alert_port : OperationalAlertPort
        Port that publishes the finding snapshot.
    heartbeat_port : HeartbeatPort
        Port that sends the heartbeat check-ins.
    provider : str
        Configured provider name used for local failure receipts.
    timeout_seconds : float
        Total phase budget split into findings and heartbeat-finish budgets.
    """

    alert_port: OperationalAlertPort
    heartbeat_port: HeartbeatPort
    provider: str
    timeout_seconds: float = ALERT_PHASE_TIMEOUT_SECONDS


@dc.dataclass(frozen=True, slots=True)
class PhaseReceipts:
    """Receipts from publishing findings and finishing a heartbeat.

    Attributes
    ----------
    publish : DeliveryReceipt
        Receipt for the findings snapshot.
    finish : DeliveryReceipt | None
        Receipt for the heartbeat finish, or ``None`` when no start succeeded.
    """

    publish: DeliveryReceipt
    finish: DeliveryReceipt | None


def validate_alert_delivery(
    labels: tuple[str, ...],
    timeouts: tuple[float, ...],
) -> None:
    """Reject empty alert identities and non-positive delivery budgets.

    Parameters
    ----------
    labels : tuple[str, ...]
        Provider, scope, and schedule values that must be non-empty.
    timeouts : tuple[float, ...]
        Delivery timeout budgets that must be positive.

    Raises
    ------
    ValueError
        If any label is empty or any timeout is not positive.
    """
    if "" in labels:
        msg = "alert provider, scope, and schedule must not be empty."
        raise ValueError(msg)
    if min(timeouts) <= 0:
        msg = "alert delivery timeouts must be positive."
        raise ValueError(msg)


def build_heartbeat_check(
    *,
    scope: str,
    schedule: str,
    monitor_name: str = HEARTBEAT_MONITOR_NAME,
) -> HeartbeatCheck:
    """Build the heartbeat configuration shared by sweeps and delivery tests.

    Parameters
    ----------
    scope : str
        Deployment environment sent as the check-in environment.
    schedule : str
        Expected crontab expression for the scheduled sweep.
    monitor_name : str
        Monitor slug to create or update.

    Returns
    -------
    HeartbeatCheck
        Check with the fixed two-minute grace and five-minute maximum runtime.
    """
    return HeartbeatCheck(
        name=monitor_name,
        scope=scope,
        schedule=schedule,
        grace_period=HEARTBEAT_GRACE_PERIOD,
        max_runtime=HEARTBEAT_MAX_RUNTIME,
    )


async def bounded_begin(
    heartbeat_port: HeartbeatPort,
    check: HeartbeatCheck,
    *,
    provider: str,
    timeout_seconds: float = HEARTBEAT_START_TIMEOUT_SECONDS,
) -> HeartbeatStart:
    """Send a heartbeat start within a timeout and return a guaranteed receipt."""
    receipt = failed_receipt(provider, "timeout")
    token: HeartbeatToken | None = None
    try:
        async with asyncio.timeout(timeout_seconds):
            receipt, token = await _deliver_begin(
                heartbeat_port,
                check,
                provider=provider,
            )
    except TimeoutError:
        pass
    return HeartbeatStart(token=token, receipt=receipt)


async def deliver_phase(
    *,
    ports: PhasePorts,
    snapshot: FindingSnapshot,
    token: HeartbeatToken | None,
    succeeded: bool,
) -> PhaseReceipts:
    """Publish findings and finish the heartbeat within reserved phase budgets."""
    publish_budget, finish_budget = _phase_budgets(
        ports.timeout_seconds,
        has_heartbeat=token is not None,
    )
    publish_receipt = await _deliver_call(
        ports.alert_port.publish(snapshot),
        provider=ports.provider,
        timeout_seconds=publish_budget,
    )
    if token is None:
        return PhaseReceipts(publish=publish_receipt, finish=None)
    finish_receipt = await _deliver_call(
        ports.heartbeat_port.finish(token, succeeded=succeeded),
        provider=ports.provider,
        timeout_seconds=finish_budget,
    )
    return PhaseReceipts(publish=publish_receipt, finish=finish_receipt)


def _phase_budgets(
    timeout_seconds: float,
    *,
    has_heartbeat: bool,
) -> tuple[float, float]:
    """Split one alert phase timeout into findings and heartbeat-finish budgets."""
    if not has_heartbeat:
        return timeout_seconds, 0.0
    finish_budget = min(HEARTBEAT_FINISH_TIMEOUT_SECONDS, timeout_seconds / 2)
    return timeout_seconds - finish_budget, finish_budget


def failed_receipt(provider: str, failure: str) -> DeliveryReceipt:
    """Build a failed receipt with a fixed local failure code."""
    return DeliveryReceipt(provider=provider, delivered=False, failure=failure)


def log_begin_failure(receipt: DeliveryReceipt) -> None:
    """Log a failed heartbeat start receipt for independent log alerts."""
    if not receipt.delivered:
        log_delivery_failure("alert_heartbeat", "begin", receipt)


def log_phase_failures(
    phase: PhaseReceipts,
    *,
    findings_phase: str,
) -> None:
    """Log failed findings and finish receipts for independent log alerts."""
    if not phase.publish.delivered:
        log_delivery_failure("alert_finding", findings_phase, phase.publish)
    if phase.finish is not None and not phase.finish.delivered:
        log_delivery_failure("alert_heartbeat", "finish", phase.finish)


def log_delivery_failure(
    event_name: str,
    phase: str,
    receipt: DeliveryReceipt,
) -> None:
    """Emit a failed-receipt alert event so a log pipeline can alert on it."""
    log_event(
        "error",
        event_name,
        delivered=False,
        failure=receipt.failure or "failed",
        provider=receipt.provider,
        phase=phase,
    )


async def _deliver_begin(
    heartbeat_port: HeartbeatPort,
    check: HeartbeatCheck,
    *,
    provider: str,
) -> tuple[DeliveryReceipt, HeartbeatToken | None]:
    """Call the heartbeat begin adapter and convert exceptions to receipts."""
    try:
        token = await heartbeat_port.begin(check)
    except TimeoutError:
        return failed_receipt(provider, "timeout"), None
    except Exception:  # ruff: ignore[catch-exception-or-base-exception] - adapter isolation requires every failure
        return failed_receipt(provider, "adapter_error"), None
    return token.begin_receipt, token


async def _deliver_call(
    request: cabc.Awaitable[DeliveryReceipt],
    *,
    provider: str,
    timeout_seconds: float,
) -> DeliveryReceipt:
    """Await an adapter call within its timeout and convert failures to receipts."""
    try:
        async with asyncio.timeout(timeout_seconds):
            return await request
    except TimeoutError:
        return failed_receipt(provider, "timeout")
    except Exception:  # ruff: ignore[catch-exception-or-base-exception] - adapter isolation requires every failure
        return failed_receipt(provider, "adapter_error")


__all__ = [
    "ALERT_PHASE_TIMEOUT_SECONDS",
    "HEARTBEAT_FINISH_TIMEOUT_SECONDS",
    "HEARTBEAT_GRACE_PERIOD",
    "HEARTBEAT_MAX_RUNTIME",
    "HEARTBEAT_MONITOR_NAME",
    "HEARTBEAT_START_TIMEOUT_SECONDS",
    "HEARTBEAT_TEST_MONITOR_NAME",
    "HeartbeatStart",
    "PhasePorts",
    "PhaseReceipts",
    "bounded_begin",
    "build_heartbeat_check",
    "deliver_phase",
    "failed_receipt",
    "log_begin_failure",
    "log_delivery_failure",
    "log_phase_failures",
    "validate_alert_delivery",
]

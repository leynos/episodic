"""Composition of operational alerting adapters for the recovery command.

The structured log adapter is always installed. When Sentry is selected, a
fan-out adapter delivers every snapshot and heartbeat to both the log and the
Sentry adapter and combines their receipts under the configured provider name.
"""

import dataclasses as dc
import uuid

import httpx

from episodic.alerting.fanout import (
    FanoutAlertAdapter,
    FanoutHeartbeatAdapter,
)
from episodic.alerting.ports import (  # ruff: ignore[typing-only-first-party-import] - dataclass annotations are evaluated at runtime.
    HeartbeatPort,
    OperationalAlertPort,
)
from episodic.alerting.sentry import SentryAlertAdapter
from episodic.alerting.structured_log import (
    StructuredLogAlertAdapter,
    StructuredLogHeartbeatAdapter,
)
from episodic.maintenance.run_recovery_settings import (  # ruff: ignore[typing-only-first-party-import] - function annotations are evaluated at runtime.
    AlertSettings,
    RecoverySettings,
)


@dc.dataclass(slots=True)
class AlertPorts:
    """Alerting ports and the owned HTTP client, when one was created.

    Attributes
    ----------
    alert_port : OperationalAlertPort
        Port used to publish finding snapshots.
    heartbeat_port : HeartbeatPort
        Port used to send heartbeat check-ins.
    client : httpx.AsyncClient | None
        Client owned by the Sentry adapter, if constructed.
    """

    alert_port: OperationalAlertPort
    heartbeat_port: HeartbeatPort
    client: httpx.AsyncClient | None = None

    async def aclose(self) -> None:
        """Close the owned HTTP client after the command finishes."""
        if self.client is not None:
            await self.client.aclose()


def build_alert_ports(
    settings: AlertSettings | RecoverySettings,
) -> AlertPorts:
    """Build alerting ports from validated settings.

    Parameters
    ----------
    settings : AlertSettings | RecoverySettings
        Settings selecting the provider and holding any parsed DSN.

    Returns
    -------
    AlertPorts
        Log-only ports for ``log``, or fan-out ports for ``sentry``.

    Raises
    ------
    RuntimeError
        If Sentry is selected without a parsed DSN.
    """
    log_alert: OperationalAlertPort = StructuredLogAlertAdapter()
    log_heartbeat: HeartbeatPort = StructuredLogHeartbeatAdapter()
    if settings.alert_provider == "log":
        return AlertPorts(alert_port=log_alert, heartbeat_port=log_heartbeat)
    if settings.sentry_dsn is None:
        msg = "Sentry alert provider requires a parsed SENTRY_DSN."
        raise RuntimeError(msg)
    client = httpx.AsyncClient()
    sentry_adapter = SentryAlertAdapter(
        client=client,
        dsn=settings.sentry_dsn,
        check_in_id_factory=uuid.uuid7,
    )
    return AlertPorts(
        alert_port=FanoutAlertAdapter(
            adapters=(log_alert, sentry_adapter),
            provider=settings.alert_provider,
        ),
        heartbeat_port=FanoutHeartbeatAdapter(
            adapters=(log_heartbeat, sentry_adapter),
            provider=settings.alert_provider,
        ),
        client=client,
    )


__all__ = [
    "AlertPorts",
    "build_alert_ports",
]

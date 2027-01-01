"""Sentry adapters for operational findings and cron heartbeats.

The adapter sends Sentry's documented HTTP check-ins and envelope requests
over an injected ``httpx.AsyncClient``. It returns a receipt for every
delivery, retries only transport errors and 5xx responses once, and never
places response content or credentials in a receipt.
"""

import asyncio
import collections.abc as cabc  # ruff: ignore[typing-only-standard-library-import] - dataclass annotation is evaluated at runtime.
import dataclasses as dc
import uuid

import httpx

from episodic.alerting.ports import (
    DeliveryReceipt,
    FindingSnapshot,
    HeartbeatCheck,
    HeartbeatToken,
)
from episodic.alerting.sentry_protocol import (
    SentryDsn,
    active_findings,
    envelope_body,
    monitor_config,
)

_PROVIDER = "sentry"
_HTTP_SUCCESS_MIN = 200
_HTTP_SUCCESS_MAX = 300
_HTTP_SERVER_ERROR_MIN = 500


@dc.dataclass(frozen=True, slots=True)
class _PostRequest:
    """One bounded HTTP POST request description."""

    url: str
    params: dict[str, str] | None = None
    json_body: dict[str, object] | None = None
    content: bytes | None = None
    headers: dict[str, str] | None = None


@dc.dataclass(frozen=True, slots=True)
class SentryAlertAdapter:
    """Publish findings and heartbeats to Sentry over an injected HTTP client.

    Attributes
    ----------
    client : httpx.AsyncClient
        Client used for every request.
    dsn : SentryDsn
        Parsed DSN providing endpoints and the public key.
    check_in_id_factory : collections.abc.Callable[[], uuid.UUID]
        Source of check-in identifiers; defaults to :func:`uuid.uuid7` and can
        be replaced by tests with a fixed identifier.
    """

    client: httpx.AsyncClient
    dsn: SentryDsn
    check_in_id_factory: cabc.Callable[[], uuid.UUID] = uuid.uuid7

    async def publish(self, snapshot: FindingSnapshot) -> DeliveryReceipt:
        """Send one envelope per active finding concurrently.

        Every envelope carries one event item, because Sentry permits at most
        one ``event`` item per envelope. All active findings are dispatched
        before any receipt is inspected, so a slow request cannot starve later
        occurrence findings.

        Parameters
        ----------
        snapshot : FindingSnapshot
            Snapshot to publish. Clear state findings are not sent.

        Returns
        -------
        DeliveryReceipt
            Receipt reporting whether Sentry acknowledged every envelope.
        """
        active = active_findings(snapshot)
        if not active:
            return _delivered()
        requests = [
            _PostRequest(
                url=self.dsn.envelope_url(),
                content=envelope_body(snapshot, finding),
                headers={
                    "Content-Type": "application/x-sentry-envelope",
                    "X-Sentry-Auth": self.dsn.auth_header(),
                },
            )
            for finding in active
        ]
        receipts = await asyncio.gather(*(self._post(request) for request in requests))
        for receipt in receipts:
            if not receipt.delivered:
                return receipt
        return _delivered()

    async def begin(self, check: HeartbeatCheck) -> HeartbeatToken:
        """Send the in-progress check-in carrying the monitor configuration.

        Parameters
        ----------
        check : HeartbeatCheck
            Monitor name, scope, schedule, and timing windows.

        Returns
        -------
        HeartbeatToken
            Correlation token with the start check-in's delivery receipt.
        """
        check_in_id = self.check_in_id_factory()
        receipt = await self._post(
            _PostRequest(
                url=self.dsn.check_in_url(check.name),
                params={
                    "status": "in_progress",
                    "check_in_id": str(check_in_id),
                    "environment": check.scope,
                },
                # Relay reads the JSON body when present and ignores query
                # parameters, so the correlation id and environment must be
                # repeated here for the start check-in to carry them.
                json_body={
                    "monitor_config": monitor_config(check),
                    "status": "in_progress",
                    "check_in_id": str(check_in_id),
                    "environment": check.scope,
                },
            )
        )
        return HeartbeatToken(
            name=check.name,
            scope=check.scope,
            check_in_id=check_in_id,
            begin_receipt=receipt,
        )

    async def finish(
        self,
        token: HeartbeatToken,
        *,
        succeeded: bool,
    ) -> DeliveryReceipt:
        """Send the terminal check-in for a previously started heartbeat.

        Parameters
        ----------
        token : HeartbeatToken
            Token returned by :meth:`begin`.
        succeeded : bool
            Whether the job outcome was successful.

        Returns
        -------
        DeliveryReceipt
            Receipt reporting whether Sentry acknowledged the finish check-in.
        """
        status = "ok" if succeeded else "error"
        return await self._post(
            _PostRequest(
                url=self.dsn.check_in_url(token.name),
                params={
                    "status": status,
                    "check_in_id": str(token.check_in_id),
                    "environment": token.scope,
                },
            )
        )

    async def _post(self, request: _PostRequest) -> DeliveryReceipt:
        """Send one request with bounded retries and a status-only failure code."""
        failure = "transport_error"
        for attempt in range(2):
            receipt, failure = await self._attempt(request)
            if receipt is not None:
                return receipt
            if attempt == 0:
                continue
        return _failed(failure)

    async def _attempt(
        self,
        request: _PostRequest,
    ) -> tuple[DeliveryReceipt | None, str]:
        """Send one attempt and return a final receipt or a retryable code."""
        try:
            response = await self._send(request)
        except TimeoutError, httpx.TimeoutException:
            return None, "timeout"
        except httpx.TransportError:
            return None, "transport_error"
        except httpx.HTTPError:
            return _failed("http_error"), "http_error"
        if _HTTP_SUCCESS_MIN <= response.status_code < _HTTP_SUCCESS_MAX:
            return _delivered(), "delivered"
        failure = f"http_{response.status_code}"
        if response.status_code >= _HTTP_SERVER_ERROR_MIN:
            return None, failure
        return _failed(failure), failure

    async def _send(self, request: _PostRequest) -> httpx.Response:
        """Issue one HTTP POST bounded by the five-second request timeout."""
        async with asyncio.timeout(5.0):
            return await self.client.post(
                request.url,
                params=request.params,
                json=request.json_body,
                content=request.content,
                headers=request.headers,
                timeout=5.0,
            )


def _delivered() -> DeliveryReceipt:
    """Return a delivered Sentry receipt."""
    return DeliveryReceipt(provider=_PROVIDER, delivered=True)


def _failed(failure: str) -> DeliveryReceipt:
    """Return a failed Sentry receipt carrying only a fixed code."""
    return DeliveryReceipt(provider=_PROVIDER, delivered=False, failure=failure)


__all__ = [
    "SentryAlertAdapter",
]

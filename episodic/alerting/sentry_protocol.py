"""Sentry DSN parsing and wire-payload construction.

This module contains no HTTP client dependency. It turns the provider-neutral
alerting values into Sentry's documented check-in and envelope JSON while
keeping every emitted field inside an explicit allow-list.
"""

import dataclasses as dc
import datetime as dt  # ruff: ignore[typing-only-standard-library-import] - dataclass annotations are evaluated at runtime.
import math
import typing as typ
import urllib.parse
import uuid

from episodic.alerting.ports import (
    FindingKind,
    FindingSeverity,
    FindingSnapshot,
    HeartbeatCheck,
    OperationalFinding,
)
from episodic.json_canonicalization import canonical_json_bytes

CLIENT_NAME = "episodic/0.1.0"
MONITOR_FAILURE_ISSUE_THRESHOLD = 2
MONITOR_RECOVERY_THRESHOLD = 1
MONITOR_TIMEZONE = "UTC"

_LEVELS = {
    FindingSeverity.INFO: "info",
    FindingSeverity.WARNING: "warning",
    FindingSeverity.ERROR: "error",
    FindingSeverity.CRITICAL: "fatal",
}
_EVENT_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "episodic.alerting.sentry.event")
_ATTRIBUTE_TAGS = frozenset({"outcome", "reclaimable", "backlog_count", "overdue"})


class SentryConfigurationError(ValueError):
    """Raised when a Sentry DSN cannot be parsed, without echoing its value."""


@dc.dataclass(frozen=True, slots=True)
class SentryDsn:
    """Parsed Sentry DSN safe to hold and pass to HTTP adapters.

    Attributes
    ----------
    base_url : str
        Scheme, host, port, and optional path prefix for the ingest server.
    project_id : str
        Numeric Sentry project identifier.
    public_key : str
        DSN public key, excluded from representations and never logged.
    """

    base_url: str
    project_id: str
    public_key: str = dc.field(repr=False)

    @classmethod
    def parse(cls, value: str) -> typ.Self:
        """Parse a DSN into its ingest base URL, project id, and public key.

        Parameters
        ----------
        value : str
            A Sentry DSN such as ``https://public@example.invalid/1``.

        Returns
        -------
        SentryDsn
            Parsed DSN whose public key is excluded from its representation.

        Raises
        ------
        SentryConfigurationError
            If the value is empty or missing required components.
        """
        raw = value.strip()
        if not raw:
            msg = "SENTRY_DSN must not be empty."
            raise SentryConfigurationError(msg)
        parsed = _split_dsn(raw)
        scheme = _dsn_scheme(parsed)
        base_url, project_id, public_key = _dsn_components(parsed, scheme)
        return cls(base_url=base_url, project_id=project_id, public_key=public_key)

    def __str__(self) -> str:
        """Return a redacted DSN description safe for logs."""
        return _join_url(self.base_url, self.project_id)

    def check_in_url(self, monitor: str) -> str:
        """Return the cron check-in URL for one monitor slug.

        Parameters
        ----------
        monitor : str
            Monitor slug naming the cron check-in.

        Returns
        -------
        str
            Ingest URL for the monitor's start and finish check-ins.
        """
        slug = urllib.parse.quote(monitor, safe="")
        return f"{self._project_root()}/cron/{slug}/{self.public_key}/"

    def envelope_url(self) -> str:
        """Return the ingest envelope URL for this project.

        Returns
        -------
        str
            Ingest URL accepting one event envelope per request.
        """
        return f"{self._project_root()}/envelope/"

    def _project_root(self) -> str:
        """Return the project ingest URL prefix shared by its endpoints."""
        return _join_url(self.base_url, "api", self.project_id)

    def auth_header(self) -> str:
        """Return the ``X-Sentry-Auth`` header value without logging secrets.

        Returns
        -------
        str
            ``X-Sentry-Auth`` header value authenticating this DSN's key.
        """
        return (
            f"Sentry sentry_version=7, sentry_client={CLIENT_NAME}, "
            f"sentry_key={self.public_key}"
        )


def _join_url(base: str, *parts: str) -> str:
    """Join a base URL with path parts without duplicating slashes."""
    return "/".join((base.rstrip("/"), *parts))


def _split_dsn(raw: str) -> urllib.parse.SplitResult:
    """Split a DSN and reject malformed hosts or ports."""
    try:
        return urllib.parse.urlsplit(raw)
    except ValueError:
        msg = "SENTRY_DSN must be a valid Sentry DSN."
        raise SentryConfigurationError(msg) from None


def _dsn_scheme(parsed: urllib.parse.SplitResult) -> str:
    """Return the lower-case DSN scheme, accepting only HTTP and HTTPS."""
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        msg = "SENTRY_DSN must use http or https."
        raise SentryConfigurationError(msg)
    return scheme


def _dsn_path_parts(parsed: urllib.parse.SplitResult) -> list[str]:
    """Return the non-empty path segments of a split DSN."""
    return [part for part in parsed.path.split("/") if part]


def _dsn_hostname(parsed: urllib.parse.SplitResult) -> str:
    """Return the validated hostname from a split DSN."""
    hostname = parsed.hostname
    if hostname is None or parsed.password is not None:
        msg = "SENTRY_DSN must name a host, public key, and numeric project."
        raise SentryConfigurationError(msg)
    return hostname


def _dsn_public_key(parsed: urllib.parse.SplitResult) -> str:
    """Return the validated public key from a split DSN."""
    username = parsed.username
    public_key = None if username is None else urllib.parse.unquote(username)
    if not public_key:
        msg = "SENTRY_DSN must name a host, public key, and numeric project."
        raise SentryConfigurationError(msg)
    return public_key


def _require_project_id(path_parts: list[str]) -> None:
    """Reject a DSN path whose last segment is not a numeric project id."""
    if not path_parts or not path_parts[-1].isdigit():
        msg = "SENTRY_DSN must name a host, public key, and numeric project."
        raise SentryConfigurationError(msg)


def _dsn_identity(
    parsed: urllib.parse.SplitResult,
    path_parts: list[str],
) -> tuple[str, str]:
    """Return the validated host and public key from a split DSN."""
    _require_project_id(path_parts)
    return _dsn_hostname(parsed), _dsn_public_key(parsed)


def _dsn_components(
    parsed: urllib.parse.SplitResult,
    scheme: str,
) -> tuple[str, str, str]:
    """Return the base URL, project id, and public key from a split DSN."""
    path_parts = _dsn_path_parts(parsed)
    hostname, public_key = _dsn_identity(parsed, path_parts)
    host = f"[{hostname}]" if ":" in hostname else hostname
    port = _dsn_port(parsed)
    netloc = host if port is None else f"{host}:{port}"
    prefix = "/".join(path_parts[:-1])
    base_url = f"{scheme}://{netloc}" if not prefix else f"{scheme}://{netloc}/{prefix}"
    return base_url, path_parts[-1], public_key


def _dsn_port(parsed: urllib.parse.SplitResult) -> int | None:
    """Return the validated DSN port, translating deferred parse errors."""
    try:
        return parsed.port
    except ValueError:
        msg = "SENTRY_DSN must be a valid Sentry DSN."
        raise SentryConfigurationError(msg) from None


def monitor_config(check: HeartbeatCheck) -> dict[str, object]:
    """Return the Sentry cron monitor configuration for a heartbeat check.

    Parameters
    ----------
    check : HeartbeatCheck
        Heartbeat name, scope, schedule, and timing windows.

    Returns
    -------
    dict[str, object]
        Monitor configuration safe to embed in the start check-in body.
    """
    return {
        "schedule": {"type": "crontab", "value": check.schedule},
        "checkin_margin": _whole_minutes(check.grace_period),
        "max_runtime": _whole_minutes(check.max_runtime),
        "failure_issue_threshold": MONITOR_FAILURE_ISSUE_THRESHOLD,
        "recovery_threshold": MONITOR_RECOVERY_THRESHOLD,
        "timezone": MONITOR_TIMEZONE,
    }


def event_payload(
    finding: OperationalFinding,
    snapshot: FindingSnapshot,
) -> dict[str, object]:
    """Build one Sentry event from an allow-list of finding fields.

    Parameters
    ----------
    finding : OperationalFinding
        Active finding whose allow-listed fields become the event.
    snapshot : FindingSnapshot
        Snapshot supplying the evaluation instant for state event ids.

    Returns
    -------
    dict[str, object]
        Sentry event payload containing only allow-listed finding fields.
    """
    identity = finding.identity
    tags = _tag_values(finding)
    payload: dict[str, object] = {
        "event_id": _event_id(finding, snapshot).hex,
        "timestamp": finding.observed_at.isoformat(),
        "level": _LEVELS[finding.severity],
        "message": finding.summary,
        "fingerprint": [identity.source, identity.condition, identity.scope],
        "tags": tags,
    }
    return payload


def envelope_body(
    snapshot: FindingSnapshot,
    finding: OperationalFinding,
) -> bytes:
    """Serialize one Sentry envelope containing a single event item.

    Sentry permits at most one ``event`` item in an envelope, so callers must
    send one envelope request for each active finding.

    Parameters
    ----------
    snapshot : FindingSnapshot
        Snapshot supplying the evaluation instant and event context.
    finding : OperationalFinding
        Active finding serialized as the envelope's single event item.

    Returns
    -------
    bytes
        UTF-8 JSON envelope with one event item.
    """
    event = event_payload(finding, snapshot)
    envelope_header: dict[str, object] = {
        "event_id": typ.cast("str", event["event_id"]),
        "sent_at": snapshot.evaluated_at.isoformat(),
    }
    event_bytes = canonical_json_bytes(event)
    item_header: dict[str, object] = {
        "type": "event",
        "length": len(event_bytes),
        "content_type": "application/json",
    }
    return (
        b"\n".join((
            canonical_json_bytes(envelope_header),
            canonical_json_bytes(item_header),
            event_bytes,
        ))
        + b"\n"
    )


def active_findings(
    snapshot: FindingSnapshot,
) -> tuple[OperationalFinding, ...]:
    """Return the snapshot's findings in active state.

    Parameters
    ----------
    snapshot : FindingSnapshot
        Snapshot whose findings are filtered by activity.

    Returns
    -------
    tuple[OperationalFinding, ...]
        Active findings in snapshot order.
    """
    return tuple(finding for finding in snapshot.findings if finding.is_active)


def _event_id(finding: OperationalFinding, snapshot: FindingSnapshot) -> uuid.UUID:
    """Return the occurrence id or a deterministic id for a state finding."""
    if finding.kind is FindingKind.OCCURRENCE:
        occurrence_id = finding.occurrence_id
        if occurrence_id is None:
            msg = "occurrence finding lacks an occurrence identifier."
            raise ValueError(msg)
        return occurrence_id
    identity = finding.identity
    key = (
        f"{identity.source}\n{identity.condition}\n{identity.scope}\n"
        f"{snapshot.evaluated_at.isoformat()}"
    )
    return uuid.uuid5(_EVENT_NAMESPACE, key)


def _tag_values(finding: OperationalFinding) -> dict[str, str]:
    """Return fixed and catalogue-attribute tags as Sentry strings."""
    identity = finding.identity
    tags = {
        "source": identity.source,
        "condition": identity.condition,
        "scope": identity.scope,
        "kind": finding.kind.value,
        "severity": finding.severity.value,
        "runbook": finding.runbook,
        "is_active": "true" if finding.is_active else "false",
    }
    if finding.since is not None:
        tags["since"] = finding.since.isoformat()
    if finding.count is not None:
        tags["count"] = str(finding.count)
    for key, value in finding.attributes.items():
        if key in _ATTRIBUTE_TAGS:
            tags[key] = _tag_scalar(value=value)
    return tags


def _tag_scalar(*, value: str | int | float | bool) -> str:
    """Render one scalar attribute as a Sentry tag string."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _whole_minutes(value: dt.timedelta) -> int:
    """Convert a positive duration to whole minutes for the Sentry config."""
    seconds = value.total_seconds()
    return max(1, math.ceil(seconds / 60))


__all__ = [
    "CLIENT_NAME",
    "SentryConfigurationError",
    "SentryDsn",
    "active_findings",
    "envelope_body",
    "event_payload",
    "monitor_config",
]

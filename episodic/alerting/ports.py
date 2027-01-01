"""Provider-neutral values and ports for operational alerting.

The contract is level-triggered for state findings and occurrence-based for
events. Adapters return a receipt for every delivery attempt; a receipt
describes provider acknowledgement only and never a person's response.
"""

import dataclasses as dc
import datetime as dt
import enum
import typing as typ
from itertools import starmap

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid


class FindingSeverity(enum.StrEnum):
    """Urgency an operator should attach to a finding."""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class FindingKind(enum.StrEnum):
    """Whether a finding is a condition state or a point-in-time event."""

    STATE = "state"
    OCCURRENCE = "occurrence"


@dc.dataclass(frozen=True, slots=True)
class FindingIdentity:
    """Stable identity of a finding across providers and evaluations.

    Attributes
    ----------
    source : str
        The emitting capability, such as ``"generation-run-recovery"``.
    condition : str
        A key from the emitting capability's fixed condition catalogue.
    scope : str
        The deployment environment the finding belongs to.
    """

    source: str
    condition: str
    scope: str


@dc.dataclass(frozen=True, slots=True)
class OperationalFinding:
    """One actionable condition or occurrence in the system's vocabulary.

    Attributes
    ----------
    identity : FindingIdentity
        Stable identity independent of runs, times, and counts.
    kind : FindingKind
        State finding or occurrence.
    severity : FindingSeverity
        Catalogue severity for this finding.
    is_active : bool
        Whether a state condition is active. Occurrences are always active.
    summary : str
        Catalogue summary, optionally filled only with a count.
    runbook : str
        Anchor in the developers' guide describing diagnosis and remedy.
    observed_at : dt.datetime
        Instant the finding was observed.
    since : dt.datetime | None
        Instant the active condition began, when known.
    count : int | None
        Count associated with the condition, when one applies.
    occurrence_id : uuid.UUID | None
        Stable identifier for an occurrence, required for occurrences.
    attributes : collections.abc.Mapping[str, str | int | float | bool]
        Scalar catalogue-declared attributes, never free text from data.
    """

    identity: FindingIdentity
    kind: FindingKind
    severity: FindingSeverity
    is_active: bool
    summary: str
    runbook: str
    observed_at: dt.datetime
    since: dt.datetime | None = None
    count: int | None = None
    occurrence_id: uuid.UUID | None = None
    attributes: cabc.Mapping[str, str | int | float | bool] = dc.field(
        default_factory=dict
    )

    def __post_init__(self) -> None:
        """Keep occurrence identity, activity, and scalar attributes valid."""
        _validate_occurrence_state(
            self.kind,
            is_active=self.is_active,
            occurrence_id=self.occurrence_id,
        )
        _validate_count(self.count)
        _validate_attributes(self.attributes)


def _validate_occurrence_state(
    kind: FindingKind,
    *,
    is_active: bool,
    occurrence_id: uuid.UUID | None,
) -> None:
    """Validate occurrence activity and identifier rules."""
    if kind is FindingKind.OCCURRENCE:
        _validate_occurrence_active(
            is_active=is_active,
            occurrence_id=occurrence_id,
        )
        return
    if occurrence_id is not None:
        msg = "state findings must not carry an occurrence identifier."
        raise ValueError(msg)


def _validate_occurrence_active(
    *,
    is_active: bool,
    occurrence_id: uuid.UUID | None,
) -> None:
    """Validate an occurrence is active and carries its identifier."""
    if not is_active:
        msg = "occurrence findings must be active."
        raise ValueError(msg)
    if occurrence_id is None:
        msg = "occurrence findings require an occurrence identifier."
        raise ValueError(msg)


def _validate_count(count: int | None) -> None:
    """Reject a negative finding count."""
    if count is not None and count < 0:
        msg = "finding count must not be negative."
        raise ValueError(msg)


def _validate_attributes(attributes: cabc.Mapping[str, object]) -> None:
    """Reject attribute mappings that are not strings to scalar values."""
    if not all(starmap(_is_scalar_attribute, attributes.items())):
        msg = "finding attributes must map strings to scalar values."
        raise TypeError(msg)


def _is_scalar_attribute(key: object, value: object) -> bool:
    """Return whether one attribute entry is a string key with a scalar value."""
    return isinstance(key, str) and isinstance(value, (str, int, float, bool))


@dc.dataclass(frozen=True, slots=True)
class FindingSnapshot:
    """One evaluation of every condition a source owns.

    Attributes
    ----------
    source : str
        The emitting capability.
    scope : str
        Deployment environment the evaluation belongs to.
    evaluated_at : dt.datetime
        Instant the evaluation was made.
    findings : tuple[OperationalFinding, ...]
        Every state condition, active or clear, plus active occurrences.
    """

    source: str
    scope: str
    evaluated_at: dt.datetime
    findings: tuple[OperationalFinding, ...]


@dc.dataclass(frozen=True, slots=True)
class DeliveryReceipt:
    """Result of one provider delivery attempt.

    Attributes
    ----------
    provider : str
        Provider or combined adapter that handled the request.
    delivered : bool
        Whether the provider acknowledged every request.
    failure : str | None
        Fixed failure code, never a provider message or response body.
    """

    provider: str
    delivered: bool
    failure: str | None = None

    def as_json(self) -> dict[str, object]:
        """Render the receipt as JSON values without any provider content.

        Returns
        -------
        dict[str, object]
            Mapping with provider, delivery flag, and fixed failure code.
        """
        return typ.cast("dict[str, object]", dc.asdict(self))


@dc.dataclass(frozen=True, slots=True)
class HeartbeatCheck:
    """Configuration of a periodic job monitor check-in.

    Attributes
    ----------
    name : str
        Monitor name.
    scope : str
        Deployment environment the monitor belongs to.
    schedule : str
        Expected schedule as a crontab expression.
    grace_period : dt.timedelta
        How late a check-in may arrive before it is missed.
    max_runtime : dt.timedelta
        How long a running job may take before it is reported overrunning.
    """

    name: str
    scope: str
    schedule: str
    grace_period: dt.timedelta
    max_runtime: dt.timedelta

    def __post_init__(self) -> None:
        """Reject empty names and non-positive timing windows."""
        if "" in {self.name, self.scope, self.schedule}:
            msg = "heartbeat name, scope, and schedule must not be empty."
            raise ValueError(msg)
        if min(self.grace_period, self.max_runtime) <= dt.timedelta(0):
            msg = "heartbeat grace period and maximum runtime must be positive."
            raise ValueError(msg)


@dc.dataclass(frozen=True, slots=True)
class HeartbeatToken:
    """Correlation token linking the start and finish of one heartbeat.

    Attributes
    ----------
    name : str
        Monitor name.
    scope : str
        Deployment environment.
    check_in_id : uuid.UUID
        Identifier shared by the start and finish check-ins.
    begin_receipt : DeliveryReceipt
        Receipt for the start check-in.
    children : tuple[HeartbeatToken, ...]
        Nested adapter tokens used only by a fan-out heartbeat adapter.
    """

    name: str
    scope: str
    check_in_id: uuid.UUID
    begin_receipt: DeliveryReceipt
    children: tuple[HeartbeatToken, ...] = ()


class OperationalAlertPort(typ.Protocol):
    """Port that publishes one finding snapshot to an alert adapter."""

    async def publish(self, snapshot: FindingSnapshot) -> DeliveryReceipt:
        """Publish one snapshot and return its provider receipt.

        Parameters
        ----------
        snapshot : FindingSnapshot
            Evaluation containing state findings and active occurrences.

        Returns
        -------
        DeliveryReceipt
            Receipt reporting whether the provider acknowledged delivery.
        """
        ...


class HeartbeatPort(typ.Protocol):
    """Port that marks the start and finish of a scheduled job check-in."""

    async def begin(self, check: HeartbeatCheck) -> HeartbeatToken:
        """Send the start check-in and return its correlation token.

        Parameters
        ----------
        check : HeartbeatCheck
            Heartbeat definition naming the monitor and timing windows.

        Returns
        -------
        HeartbeatToken
            Correlation token carrying the start check-in's receipt.
        """
        ...

    async def finish(
        self,
        token: HeartbeatToken,
        *,
        succeeded: bool,
    ) -> DeliveryReceipt:
        """Send the finish check-in for a previously started heartbeat.

        Parameters
        ----------
        token : HeartbeatToken
            Correlation token returned by :meth:`begin`.
        succeeded : bool
            Whether the job outcome was successful.

        Returns
        -------
        DeliveryReceipt
            Receipt reporting whether the provider acknowledged the finish.
        """
        ...


__all__ = [
    "DeliveryReceipt",
    "FindingIdentity",
    "FindingKind",
    "FindingSeverity",
    "FindingSnapshot",
    "HeartbeatCheck",
    "HeartbeatPort",
    "HeartbeatToken",
    "OperationalAlertPort",
    "OperationalFinding",
]

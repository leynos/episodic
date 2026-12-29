"""Usage, routing, and provenance values for speech synthesis results.

Usage separates billable provider metrics from Episodic's own observations, so
pricing never sees an unpriced metric. The route names the adapter, provider,
model, and priced operation, and provenance records the attempt and timestamps.
"""

import dataclasses as dc
import typing as typ

from episodic.cost.ports import UsageSource
from episodic.speech.contracts import _reduction, _validation

if typ.TYPE_CHECKING:
    import datetime as dt

_METRIC_PAIR_LENGTH = 2


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class SpeechUsage:
    """Billable and observed usage metrics for one speech attempt.

    Attributes
    ----------
    billable : tuple[tuple[str, int], ...]
        Provider-charged metrics in the provider's own units, sorted by name.
    observed : tuple[tuple[str, int], ...]
        Episodic measurements for reconciliation, sorted by name.
    source : UsageSource
        Whether the metrics came from the provider or were estimated.
    is_complete : bool
        Whether the provider reported every metric it charges for.
    """

    billable: tuple[tuple[str, int], ...]
    observed: tuple[tuple[str, int], ...]
    source: UsageSource
    is_complete: bool

    def __post_init__(self) -> None:
        """Validate metric names, values, order, source, and completeness."""
        _require_metric_pairs(self.billable, "billable")
        _require_metric_pairs(self.observed, "observed")
        _validation.require_instance(self.source, UsageSource, "source")
        if self.source is UsageSource.ROLLUP:
            msg = "source must be provider or estimated."
            raise ValueError(msg)
        _validation.require_bool(self.is_complete, "is_complete")


def _require_metric_pairs(value: object, field: str) -> None:
    """Require a sorted tuple of unique metric identifiers and values."""
    if type(value) is not tuple:
        msg = f"{field} must be a tuple."
        raise TypeError(msg)
    previous = ""
    for entry in value:
        name = _validated_metric_name(entry, field)
        if name <= previous:
            msg = f"{field} metric names must be sorted and unique."
            raise ValueError(msg)
        previous = name


def _validated_metric_name(entry: object, field: str) -> str:
    """Validate one (name, value) metric pair and return its name."""
    if type(entry) is not tuple or len(entry) != _METRIC_PAIR_LENGTH:
        msg = f"{field} entries must be (name, value) tuples."
        raise TypeError(msg)
    name = typ.cast("str", entry[0])
    amount = typ.cast("int", entry[1])
    _validation.require_identifier(name, field)
    _validation.require_non_negative_int(amount, field)
    return name


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class SpeechRoute:
    """Who was called and how the call is priced.

    Attributes
    ----------
    adapter : str
        Identifier of the Episodic adapter implementation.
    provider : str
        Identifier of the party called and billed.
    model : str
        Label matching the pricing snapshot's model key.
    operation : str
        Identifier of the priced operation.
    """

    adapter: str
    provider: str
    model: str
    operation: str

    def __post_init__(self) -> None:
        """Validate identifiers and the model label."""
        _validation.require_identifier(self.adapter, "adapter")
        _validation.require_identifier(self.provider, "provider")
        _validation.require_label(self.model, "model")
        _validation.require_identifier(self.operation, "operation")


@dc.dataclass(frozen=True, slots=True, kw_only=True)
class SpeechProvenance:
    """Trace of the attempt that produced a speech result.

    Attributes
    ----------
    route : SpeechRoute
        Adapter, provider, model, and operation that rendered.
    model_revision : str | None
        Provider-reported immutable model version, when one exists.
    attempt : int
        Attempt number of the logical call.
    provider_request_id : str | None
        Provider-reported request identifier, when usable.
    submitted_at : dt.datetime
        Timezone-aware submission instant with an exact fixed-offset
        :class:`datetime.timezone`. ``zoneinfo.ZoneInfo`` and other timezone
        types are rejected because their reconstruction can depend on process
        caches or carry non-importable state.
    completed_at : dt.datetime
        Timezone-aware completion instant with the same fixed-offset timezone
        rule. ``zoneinfo.ZoneInfo`` and other timezone types are rejected.
    """

    route: SpeechRoute
    model_revision: str | None
    attempt: int
    provider_request_id: str | None
    submitted_at: dt.datetime
    completed_at: dt.datetime

    def __post_init__(self) -> None:
        """Validate route, identifiers, attempt, and timestamps."""
        _validation.require_instance(self.route, SpeechRoute, "route")
        _require_optional_token(self.model_revision, "model_revision")
        _validation.require_attempt(self.attempt, "attempt")
        _require_optional_token(self.provider_request_id, "provider_request_id")
        _validation.require_timezone_aware(self.submitted_at, "submitted_at")
        _validation.require_timezone_aware(self.completed_at, "completed_at")
        # Compare UTC instants so DST folds and differing zones do not make
        # wall-clock readings disagree with the actual ordering.
        submitted = _validation.utc_instant_microseconds(self.submitted_at)
        completed = _validation.utc_instant_microseconds(self.completed_at)
        if completed < submitted:
            msg = "completed_at must not be earlier than submitted_at."
            raise ValueError(msg)

    def __getstate__(self) -> tuple[object, ...]:
        """Return pickle state with timestamp folds encoded explicitly."""
        return (
            self.route,
            self.model_revision,
            self.attempt,
            self.provider_request_id,
            _reduction.encode_timestamp(self.submitted_at),
            _reduction.encode_timestamp(self.completed_at),
        )

    def __setstate__(self, state: object) -> None:
        """Restore timestamp folds from :meth:`__getstate__` state."""
        (
            route,
            revision,
            attempt,
            request_id,
            submitted,
            completed,
        ) = typ.cast("tuple[object, object, object, object, object, object]", state)
        object.__setattr__(self, "route", route)
        object.__setattr__(self, "model_revision", revision)
        object.__setattr__(self, "attempt", attempt)
        object.__setattr__(self, "provider_request_id", request_id)
        object.__setattr__(
            self,
            "submitted_at",
            _reduction.decode_timestamp(submitted),
        )
        object.__setattr__(
            self,
            "completed_at",
            _reduction.decode_timestamp(completed),
        )


def _require_optional_token(value: object, field: str) -> None:
    """Require a token when *value* is present."""
    if value is not None:
        _validation.require_token(value, field)

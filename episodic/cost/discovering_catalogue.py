"""Resolve evaluator prices from an immutable discovery view.

`DiscoveringPricingCatalogue` implements `PricingCataloguePort` for the API
runtime. A subject owned by an evaluator binding resolves from that binding's
stored revisions in an immutable `PricingCatalogueView`; every other subject
is delegated to the rate-card catalogue. Resolution performs no input/output,
awaits nothing, and takes no lock discovery holds.
"""

import dataclasses as dc
import datetime as dt
import types
import typing as typ

from episodic.cost.pricing_discovery_ports import (
    BindingStatus,
    EvaluatorPricingBinding,
    PricingBindingConflictError,
    PricingDiscoveryPendingError,
    PricingDiscoveryRefusedError,
    RateCardCatalogue,
)
from episodic.cost.pricing_selection import select_effective_snapshot

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.cost.pricing_snapshot import PricingSnapshot, PricingSubject

_TIMESTAMP_TIMEZONE_ERROR = (
    "pricing snapshot timestamps must include timezone information."
)


def _utc_now() -> dt.datetime:
    """Return the current UTC instant."""
    return dt.datetime.now(dt.UTC)


@dc.dataclass(frozen=True, slots=True)
class BindingState:
    """Immutable discovery state for one configured evaluator binding.

    Attributes
    ----------
    revisions : tuple[PricingSnapshot, ...]
        Stored revisions in selection order.
    status : BindingStatus
        Current discovery state.
    last_success_at : datetime.datetime or None
        Instant of the last successful discovery, including restored revisions.
    refused_since : datetime.datetime or None
        Instant from which resolution must refuse the current contract.
    refusal_category : str or None
        Bounded category of the refusal in force.
    refusal_detail : str or None
        Operator-facing detail of the refusal in force.
    """

    revisions: tuple[PricingSnapshot, ...] = ()
    status: BindingStatus = BindingStatus.WARMING
    last_success_at: dt.datetime | None = None
    refused_since: dt.datetime | None = None
    refusal_category: str | None = None
    refusal_detail: str | None = None

    def __post_init__(self) -> None:
        """Freeze the revision sequence so the state is immutable."""
        object.__setattr__(self, "revisions", tuple(self.revisions))


@dc.dataclass(frozen=True, slots=True)
class PricingCatalogueView:
    """Deeply immutable snapshot of every binding's state and a generation.

    Attributes
    ----------
    states : collections.abc.Mapping[PricingSubject, BindingState]
        Read-only mapping from bound subject to its state.
    generation : int
        Monotonic generation used to reject older installed views.
    """

    states: cabc.Mapping[PricingSubject, BindingState]
    generation: int = 0

    def __post_init__(self) -> None:
        """Copy states into a read-only mapping so the view stays immutable."""
        frozen = types.MappingProxyType(dict(self.states))
        object.__setattr__(self, "states", frozen)


class DiscoveringPricingCatalogue:
    """Resolve rate-card subjects and discovered evaluator subjects together."""

    def __init__(
        self,
        rate_cards: RateCardCatalogue,
        bindings: tuple[EvaluatorPricingBinding, ...],
        *,
        now: cabc.Callable[[], dt.datetime] = _utc_now,
    ) -> None:
        """Validate binding conflicts and install an empty warming view.

        Parameters
        ----------
        rate_cards : RateCardCatalogue
            Catalogue that resolves every subject not owned by a binding.
        bindings : tuple[EvaluatorPricingBinding, ...]
            Configured evaluator pricing bindings.
        now : collections.abc.Callable[[], datetime.datetime], optional
            Clock used when a caller resolves without an explicit instant.

        Raises
        ------
        PricingBindingConflictError
            If two bindings or a binding and a loaded rate card claim one
            subject.
        """  # ruff: ignore[docstring-extraneous-exception]  # Raised by _validate_bindings.
        self._rate_cards = rate_cards
        self._bindings = tuple(bindings)
        self._now = now
        self._subjects = self._validate_bindings()
        self._binding_names = {
            binding.subject: binding.name for binding in self._bindings
        }
        self._view = PricingCatalogueView(
            {binding.subject: BindingState() for binding in self._bindings},
            generation=0,
        )

    def _validate_bindings(self) -> frozenset[PricingSubject]:
        """Reject duplicate or rate-card-conflicting binding subjects."""
        rate_card_subjects = {
            snapshot.subject for snapshot in self._rate_cards.loaded_snapshots()
        }
        seen: dict[PricingSubject, str] = {}
        for binding in self._bindings:
            subject = binding.subject
            previous = seen.get(subject)
            if previous is not None:
                msg = (
                    f"Pricing bindings {previous!r} and {binding.name!r} both "
                    f"price {subject}."
                )
                raise PricingBindingConflictError(msg)
            if subject in rate_card_subjects:
                msg = (
                    f"Pricing binding {binding.name!r} prices {subject}, which "
                    "is already priced by a rate card."
                )
                raise PricingBindingConflictError(msg)
            seen[subject] = binding.name
        return frozenset(seen)

    @property
    def bindings(self) -> tuple[EvaluatorPricingBinding, ...]:
        """Configured bindings in their configured order."""
        return self._bindings

    @property
    def loaded_rate_cards(self) -> tuple[PricingSnapshot, ...]:
        """Every snapshot loaded from rate cards."""
        return self._rate_cards.loaded_snapshots()

    def install(self, view: PricingCatalogueView) -> None:
        """Install an equal or newer view, ignoring an older generation.

        An equal-generation view intentionally replaces the current one so a
        refreshed view for the same generation is never discarded.

        Parameters
        ----------
        view : PricingCatalogueView
            Candidate view built by the refresher.

        Raises
        ------
        ValueError
            If the view's subject set differs from the configured bindings.
        """
        current = self._view
        if view.generation < current.generation:
            return
        if frozenset(view.states) != self._subjects:
            msg = "Pricing catalogue view subjects must match configured bindings."
            raise ValueError(msg)
        self._view = view

    async def resolve(
        self,
        subject: PricingSubject,
        *,
        at: dt.datetime | None = None,
    ) -> PricingSnapshot:
        """Resolve a subject from the installed view or the rate cards.

        Parameters
        ----------
        subject : PricingSubject
            Service kind, provider, model, and operation to price.
        at : datetime.datetime or None, optional
            Timezone-aware instant to resolve at; defaults to the clock.

        Returns
        -------
        PricingSnapshot
            Snapshot that prices the subject at the instant.

        Raises
        ------
        PricingDiscoveryPendingError
            If the subject's binding has no stored revision yet.
        PricingDiscoveryRefusedError
            If the binding refused its current contract at or before ``at``.
        LookupError
            If no stored or rate-card snapshot applies.
        ValueError
            If the resolution instant is not timezone-aware.
        """  # ruff: ignore[docstring-extraneous-exception]  # Delegates to the shared selector.
        state = self._view.states.get(subject)
        if state is None:
            return await self._rate_cards.resolve(subject, at=at)
        instant = _resolve_instant(at, self._now)
        binding_name = self._binding_names[subject]
        _require_published_state(state, binding_name, instant)
        return select_effective_snapshot(state.revisions, subject, instant)


def _resolve_instant(
    at: dt.datetime | None,
    clock: cabc.Callable[[], dt.datetime],
) -> dt.datetime:
    """Resolve a timezone-aware instant from an explicit value or the clock."""
    instant = clock() if at is None else at
    if instant.tzinfo is None:
        raise ValueError(_TIMESTAMP_TIMEZONE_ERROR)
    return instant


def _require_published_state(
    state: BindingState,
    binding_name: str,
    instant: dt.datetime,
) -> None:
    """Refuse a refused or warming binding before selecting a revision."""
    if _is_refused_at(state, instant):
        raise PricingDiscoveryRefusedError(
            binding_name,
            category=state.refusal_category or "refused",
            detail=state.refusal_detail,
        )
    if not state.revisions:
        raise PricingDiscoveryPendingError(
            binding_name,
            category=state.status.value,
        )


def _is_refused_at(state: BindingState, instant: dt.datetime) -> bool:
    """Return whether the binding's refusal is in force at the instant."""
    if state.status is not BindingStatus.REFUSED:
        return False
    return state.refused_since is None or instant >= state.refused_since

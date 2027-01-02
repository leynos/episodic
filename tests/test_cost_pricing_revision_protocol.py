"""Hypothesis revision-protocol tests for discovered evaluator prices.

Two catalogues share one in-memory ledger while documents are published and
refreshed, clocks are skewed, and processes restart. The invariants compare the
stored revisions and each installed view against an independent timeline
oracle.
"""

import asyncio
import contextlib
import dataclasses as dc
import datetime as dt
import pathlib
import random
import tempfile
import typing as typ

from hypothesis import HealthCheck, event, settings
from hypothesis import strategies as st
from hypothesis.core import currently_in_test_context
from hypothesis.stateful import (
    RuleBasedStateMachine,
    invariant,
    rule,
    run_state_machine_as_test,
)

from episodic.cost.discovering_catalogue import DiscoveringPricingCatalogue
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.pricing_discovery_ports import (
    EvaluatorPricingBinding,
    PricingDiscoveryPendingError,
)
from episodic.cost.pricing_refresh_state import RefreshPolicy
from episodic.cost.pricing_refresher import (
    PricingDiscoveryRefresher,
    RefreshRuntime,
)
from tests.cost_pricing_refresher_support import (
    BOUND_SUBJECT,
    FakeLedger,
    force_refresher_due,
    make_binding,
    make_snapshot,
    no_sleep,
)
from tests.generation_run_launcher_observation_support import RecordingMetrics

if typ.TYPE_CHECKING:
    from episodic.cost.pricing_discovery import Sla4OaiPricingSource
    from episodic.cost.pricing_snapshot import PricingSnapshot

_BASE = dt.datetime(2026, 6, 1, 12, 0, tzinfo=dt.UTC)
_MICROSECOND = dt.timedelta(microseconds=1)


def _event(label: str) -> None:
    """Record a Hypothesis coverage event only inside a running test."""
    if currently_in_test_context():
        event(label)


@dc.dataclass(frozen=True, slots=True)
class _Revision:
    """One expected stored revision in discovery order."""

    amount: int
    effective_from: dt.datetime | None
    snapshot: PricingSnapshot


class _Source:
    """Discovery source serving the currently published price."""

    def __init__(
        self,
        binding: EvaluatorPricingBinding,
        machine: _RevisionProtocol,
        index: int,
    ) -> None:
        """Bind the source to one catalogue's clock and shared publication."""
        self.binding = binding
        self._machine = machine
        self._index = index

    async def discover(self, *, timeout_seconds: float) -> PricingSnapshot:
        """Return the snapshot for the published price at this clock instant."""
        del timeout_seconds
        return make_snapshot(
            BOUND_SUBJECT,
            amount=self._machine.published,
            retrieved_at=self._machine.clock_of(self._index),
        )


@dc.dataclass(frozen=True, slots=True)
class _Handle:
    """One catalogue process sharing the ledger."""

    catalogue: DiscoveringPricingCatalogue
    refresher: PricingDiscoveryRefresher


def _oracle(
    timeline: tuple[_Revision, ...],
    instant: dt.datetime,
) -> _Revision:
    """Return the revision in force at *instant* from a view timeline."""
    selected = timeline[0]
    for revision in timeline[1:]:
        assert revision.effective_from is not None, "later revisions must be dated"
        if revision.effective_from <= instant:
            selected = revision
        else:
            break
    return selected


class _RevisionProtocol(RuleBasedStateMachine):
    """Operation sequences over two catalogues sharing one revision ledger."""

    def __init__(self) -> None:
        """Create an isolated ledger, two catalogues, and their clocks."""
        super().__init__()
        self._loop = asyncio.new_event_loop()
        self._resources = contextlib.ExitStack()
        self._cards = pathlib.Path(
            self._resources.enter_context(
                tempfile.TemporaryDirectory(prefix="episodic-revisions-")
            )
        )
        self._ledger = FakeLedger()
        self._binding = make_binding("pedante", BOUND_SUBJECT)
        self._published = 1
        self._clocks = [_BASE, _BASE]
        self._timeline: list[_Revision] = []
        self._views: dict[int, tuple[_Revision, ...]] = {0: (), 1: ()}
        self._handles = {index: self._build_handle(index) for index in (0, 1)}

    @property
    def published(self) -> int:
        """Currently published price amount."""
        return self._published

    def clock_of(self, index: int) -> dt.datetime:
        """Return one catalogue's current clock instant."""
        return self._clocks[index]

    def _build_handle(self, index: int) -> _Handle:
        """Build a catalogue and refresher using the process clock."""
        clock = lambda: self._clocks[index]  # ruff: ignore[lambda-assignment]  # Captured per process.
        catalogue = DiscoveringPricingCatalogue(
            FilePricingCatalogue(self._cards, now=clock),
            (self._binding,),
            now=clock,
        )
        refresher = PricingDiscoveryRefresher(
            catalogue,
            (typ.cast("Sla4OaiPricingSource", _Source(self._binding, self, index)),),
            self._ledger,
            runtime=RefreshRuntime(
                policy=RefreshPolicy(
                    refresh_interval_seconds=60.0,
                    discovery_timeout_seconds=5.0,
                    max_revisions_per_day=10_000,
                ),
                metrics=RecordingMetrics(),
                clock=clock,
                sleep=no_sleep,
                rng=random.Random(1234),  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Deterministic test jitter.
            ),
        )
        return _Handle(catalogue=catalogue, refresher=refresher)

    def _record_expected_revision(self, index: int) -> None:
        """Append the revision a discovery at the current clock must store."""
        if self._timeline and self._timeline[-1].amount == self._published:
            _event("reuse")
            return
        effective = self._next_effective_instant(index)
        if self._timeline and effective is None:
            return
        instant = self._clocks[index] if effective is None else effective
        snapshot = make_snapshot(
            BOUND_SUBJECT,
            amount=self._published,
            retrieved_at=instant,
            effective_from=effective,
        )
        _event(
            "return_to_earlier_content"
            if any(item.amount == self._published for item in self._timeline)
            else "content_change"
        )
        self._timeline.append(
            _Revision(
                amount=self._published,
                effective_from=effective,
                snapshot=snapshot,
            )
        )

    def _next_effective_instant(self, index: int) -> dt.datetime | None:
        """Return the dated effective instant, or None for a stale fetch."""
        if not self._timeline:
            return None
        instant = self._clocks[index]
        latest = self._timeline[-1]
        if latest.effective_from is None:
            if instant < latest.snapshot.retrieved_at:
                _event("stale_fetch")
                return None
            return instant
        if instant < latest.effective_from:
            _event("stale_fetch")
            return None
        if instant == latest.effective_from:
            _event("clamped_simultaneous")
            return latest.effective_from + _MICROSECOND
        return instant

    def _check_ledger(self) -> None:
        """Assert the ledger equals the expected timeline."""
        stored = tuple(
            revision.snapshot
            for revision in self._ledger.revisions_by_subject.get(BOUND_SUBJECT, ())
        )
        assert [snapshot.content_hash for snapshot in stored] == [
            revision.snapshot.content_hash for revision in self._timeline
        ], "stored revisions must equal the expected discovery timeline"

    def _check_resolve_at(self, index: int, instant: dt.datetime) -> None:
        """Assert one installed view resolves as the timeline oracle says."""
        view = self._views[index]
        catalogue = self._handles[index].catalogue
        try:
            resolved = self._loop.run_until_complete(
                catalogue.resolve(BOUND_SUBJECT, at=instant)
            )
        except PricingDiscoveryPendingError:
            assert not view, "a pending error is only valid with no installed view"
            return
        assert view, "a catalogue with no revisions cannot resolve"
        expected = _oracle(view, instant)
        assert resolved.content_hash == expected.snapshot.content_hash, (
            f"resolve at {instant!r} must select amount {expected.amount}"
        )

    def _check_view(self, index: int) -> None:
        """Check the installed view at every timeline boundary and past instants."""
        view = self._views[index]
        instants: list[dt.datetime] = [
            _BASE - dt.timedelta(days=1),
            _BASE,
            _BASE + dt.timedelta(days=1),
        ]
        for revision in view:
            if revision.effective_from is None:
                continue
            instants.extend((
                revision.effective_from - _MICROSECOND,
                revision.effective_from,
                revision.effective_from + _MICROSECOND,
            ))
        for instant in instants:
            self._check_resolve_at(index, instant)
        if len(view) > 1:
            _event("past_instant_resolution")

    @rule(amount=st.sampled_from((1, 2, 3)))
    def publish(self, amount: int) -> None:
        """Publish one document from the small content pool."""
        self._published = amount

    @rule(index=st.sampled_from((0, 1)))
    def refresh(self, index: int) -> None:
        """Run a discovery pass and install the refreshed view."""
        refresher = self._handles[index].refresher
        force_refresher_due(refresher)
        self._loop.run_until_complete(refresher.run_pass())
        self._record_expected_revision(index)
        self._views[index] = tuple(self._timeline)
        self._check_ledger()
        self._check_view(index)

    @rule(index=st.sampled_from((0, 1)))
    def restart(self, index: int) -> None:
        """Restart a process and run its first pass against the shared ledger."""
        _event("restart")
        self._handles[index] = self._build_handle(index)
        self._views[index] = ()
        force_refresher_due(self._handles[index].refresher)
        self._loop.run_until_complete(self._handles[index].refresher.run_pass())
        self._record_expected_revision(index)
        self._views[index] = tuple(self._timeline)
        self._check_ledger()
        self._check_view(index)

    @rule(
        index=st.sampled_from((0, 1)),
        seconds=st.sampled_from((-3600, -60, 0, 60, 3600)),
    )
    def skew_clock(self, index: int, seconds: int) -> None:
        """Move one process's clock forwards or backwards."""
        if seconds < 0:
            _event("skew_backwards")
        self._clocks[index] += dt.timedelta(seconds=seconds)

    def resolve_at_instant(self, index: int, instant: dt.datetime) -> None:
        """Resolve one explicit instant through an installed view."""
        latest = self._timeline[-1].effective_from if self._timeline else None
        if latest is not None and instant < latest:
            _event("past_instant_resolution")
        self._check_resolve_at(index, instant)

    @rule(
        index=st.sampled_from((0, 1)),
        offset=st.integers(-86400, 86400),
    )
    def resolve_at(self, index: int, offset: int) -> None:
        """Resolve an explicit instant through one installed view."""
        self.resolve_at_instant(index, _BASE + dt.timedelta(seconds=offset))

    @invariant()
    def stored_revisions_are_well_formed(self) -> None:
        """Assert the first revision is undated and later effective dates increase."""
        self._check_ledger()
        if not self._timeline:
            return
        effective = [item.effective_from for item in self._timeline]
        assert effective[0] is None, "the first revision must be undated"
        later = typ.cast("list[dt.datetime]", effective[1:])
        assert all(item is not None for item in effective[1:]), (
            "every later revision must be dated"
        )
        assert later == sorted(later), "later effective dates must be ordered"
        assert len(set(later)) == len(later), "later effective dates must be distinct"

    def teardown(self) -> None:
        """Close the dedicated loop and remove the temporary card directory."""
        self._loop.close()
        self._resources.close()


def test_named_sequence_covers_reuse_change_return_skew_and_restart() -> None:
    """A named sequence exercises every revision-protocol event class."""
    machine = _RevisionProtocol()
    try:
        machine.refresh(0)
        machine.refresh(0)
        machine.publish(2)
        machine.refresh(0)
        machine.publish(1)
        machine.refresh(1)
        machine.skew_clock(0, -3600)
        machine.publish(3)
        machine.refresh(0)
        assert [item.amount for item in machine._timeline] == [1, 2, 1], (
            "a stale backwards-clock fetch must not displace the newer revision"
        )
        machine.skew_clock(0, 7200)
        machine.refresh(0)
        machine.restart(1)
        machine.restart(1)
        machine.resolve_at_instant(1, _BASE - dt.timedelta(days=1))
    finally:
        machine.teardown()

    assert [item.amount for item in machine._timeline] == [1, 2, 1, 3], (
        "a later fetch after clock recovery must record the new revision"
    )
    third_effective = machine._timeline[2].effective_from
    assert third_effective is not None, "the third revision must be dated"
    assert machine._timeline[3].effective_from is not None, (
        "the accepted later change must be dated"
    )
    assert machine._timeline[3].effective_from > third_effective, (
        "the accepted later change must follow its predecessor"
    )
    assert len(machine._ledger.revisions_by_subject[BOUND_SUBJECT]) == 4, (
        "the shared ledger must hold exactly the four revisions"
    )


def test_revision_protocol_matches_an_independent_timeline() -> None:
    """Any operation sequence keeps revisions and views consistent."""
    run_state_machine_as_test(
        _RevisionProtocol,
        settings=settings(
            max_examples=25,
            stateful_step_count=15,
            deadline=None,
            suppress_health_check=[HealthCheck.too_slow],
        ),
    )

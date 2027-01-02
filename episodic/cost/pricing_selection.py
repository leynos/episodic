"""Pure effective-date selection shared by pricing catalogues.

Every pricing catalogue answers the same question: which snapshot for a subject
applies at an instant? Keeping that rule in one pure module lets the file-backed
rate-card catalogue and the discovering catalogue select identically without
sharing storage or input/output.

Examples
--------
>>> snapshot = select_effective_snapshot(cards, subject, instant)
>>> pair = find_ambiguous_pair((("first.yaml", snapshot), ("second.yaml", other)))
"""

import dataclasses as dc
import datetime as dt
import typing as typ

from episodic.cost.pricing_snapshot_hash import canonical_pricing_document

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.cost.pricing_snapshot import PricingSnapshot, PricingSubject

_EARLIEST = dt.datetime.min.replace(tzinfo=dt.UTC)
_TIMESTAMP_TIMEZONE_ERROR = (
    "pricing snapshot timestamps must include timezone information."
)


def _effective_instant(snapshot: PricingSnapshot) -> dt.datetime:
    """Return the effective instant, with unset meaning "always"."""
    if snapshot.effective_from is None:
        return _EARLIEST
    return snapshot.effective_from


def _selection_key(snapshot: PricingSnapshot) -> tuple[dt.datetime, dt.datetime, str]:
    """Order candidates by effective date, then by later row identity."""
    # A same-instant duplicate can only reach selection through an untestable
    # cross-process race; choosing the later retrieved row, then the larger hash,
    # keeps resolution deterministic instead of depending on iteration order.
    return (
        _effective_instant(snapshot),
        snapshot.retrieved_at,
        snapshot.content_hash,
    )


def select_effective_snapshot(
    snapshots: cabc.Iterable[PricingSnapshot],
    subject: PricingSubject,
    at: dt.datetime,
) -> PricingSnapshot:
    """Select the latest snapshot effective at an instant for one subject.

    Parameters
    ----------
    snapshots : collections.abc.Iterable[PricingSnapshot]
        Candidate snapshots, possibly for several subjects and instants.
    subject : PricingSubject
        Service kind, provider, model, and operation to price.
    at : datetime.datetime
        Timezone-aware instant to resolve at.

    Returns
    -------
    PricingSnapshot
        Matching snapshot with the greatest effective instant that is not
        after ``at``; an unset ``effective_from`` applies to every instant.

    Raises
    ------
    ValueError
        If ``at`` is not timezone-aware.
    LookupError
        If no snapshot matches the subject and is effective at the instant.

    Examples
    --------
    >>> select_effective_snapshot((may_card, june_card), subject, instant).subject
    PricingSubject(...)
    """
    if at.tzinfo is None:
        raise ValueError(_TIMESTAMP_TIMEZONE_ERROR)
    candidates = [
        snapshot
        for snapshot in snapshots
        if snapshot.subject == subject and _effective_instant(snapshot) <= at
    ]
    if not candidates:
        msg = (
            "No pricing snapshot found for "
            f"{subject.service_kind}/{subject.provider_name}/"
            f"{subject.model}/{subject.operation}."
        )
        raise LookupError(msg)
    return max(candidates, key=_selection_key)


def find_ambiguous_pair[LabelT](
    labelled_snapshots: cabc.Iterable[tuple[LabelT, PricingSnapshot]],
) -> tuple[LabelT, LabelT] | None:
    """Find the first two labels sharing a subject and effective instant.

    Parameters
    ----------
    labelled_snapshots : collections.abc.Iterable[tuple[LabelT, PricingSnapshot]]
        Pairs of caller label and snapshot to check for duplicates.

    Returns
    -------
    tuple[LabelT, LabelT] or None
        The first conflicting pair of labels, or ``None`` when every subject
        and effective instant is unique.

    Examples
    --------
    >>> find_ambiguous_pair((("a.yaml", card), ("b.yaml", card)))
    ('a.yaml', 'b.yaml')
    """
    seen: dict[tuple[PricingSubject, dt.datetime | None], LabelT] = {}
    for label, snapshot in labelled_snapshots:
        key = (snapshot.subject, snapshot.effective_from)
        previous = seen.get(key)
        if previous is not None:
            return previous, label
        seen[key] = label
    return None


def has_same_pricing_content(a: PricingSnapshot, b: PricingSnapshot) -> bool:
    """Return whether two snapshots price identically.

    Every hashed field is compared except the retrieval instant and effective
    date, which describe when a revision was observed rather than what it
    prices.

    Parameters
    ----------
    a : PricingSnapshot
        First snapshot to compare.
    b : PricingSnapshot
        Second snapshot to compare.

    Returns
    -------
    bool
        ``True`` when both snapshots would price every call the same way.

    Examples
    --------
    >>> has_same_pricing_content(first_card, second_card)
    False
    """
    left = canonical_pricing_document(a)
    right = canonical_pricing_document(b)
    for field in ("retrieved_at", "effective_from"):
        left.pop(field)
        right.pop(field)
    return left == right


def next_revision(
    latest: PricingSnapshot | None,
    candidate: PricingSnapshot,
) -> PricingSnapshot | None:
    """Compute the dated revision a newly discovered price should become.

    Parameters
    ----------
    latest : PricingSnapshot or None
        The currently latest stored revision, or ``None`` when none exists.
    candidate : PricingSnapshot
        Snapshot built from the freshest discovery.

    Returns
    -------
    PricingSnapshot or None
        ``None`` when the candidate prices identically to ``latest`` or was
        fetched before the latest revision and is therefore stale. The first
        revision carries no ``effective_from`` so it applies to earlier
        instants. A changed revision is dated at its fetch instant; a
        simultaneous fetch is clamped one microsecond after the latest dated
        revision so stored effective dates stay distinct.

    Examples
    --------
    >>> next_revision(None, candidate).effective_from is None
    True
    """
    if latest is None:
        return dc.replace(candidate, effective_from=None)
    if has_same_pricing_content(latest, candidate):
        return None
    instant = candidate.retrieved_at
    latest_effective = latest.effective_from
    if latest_effective is None:
        # The first revision is undated and applies everywhere; a candidate
        # fetched before it is stale and must not displace it.
        if instant < latest.retrieved_at:
            return None
        return dc.replace(candidate, retrieved_at=instant, effective_from=instant)
    if instant < latest_effective:
        return None
    if instant == latest_effective:
        instant = latest_effective + dt.timedelta(microseconds=1)
    return dc.replace(candidate, retrieved_at=instant, effective_from=instant)

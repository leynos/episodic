"""Unit tests for the spool save and merge policy."""

import datetime as dt
import uuid

from episodic.canonical.generation_usage_spool_ports import UsageSpoolRecord
from episodic.canonical.storage.usage_spool_save import (
    payload_covers,
    select_preferred,
)

RUN_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
PROOF = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
EARLY = dt.datetime(2026, 6, 1, 10, 0, tzinfo=dt.UTC)
LATE = dt.datetime(2026, 6, 1, 10, 5, tzinfo=dt.UTC)
SNAPSHOT: dict[str, object] = {
    "effective_from": "2026-06-01T00:00:00+00:00",
    "provider_name": "openai",
}


def _record(
    *,
    captured_at: dt.datetime,
    snapshot: dict[str, object] | None = None,
) -> UsageSpoolRecord:
    """Build one spool record with optional pricing snapshot facts."""
    draft_payload: dict[str, object] = {
        "usage": {"input_tokens": 10, "output_tokens": 20},
    }
    if snapshot is not None:
        draft_payload["pricing_snapshot"] = snapshot
    return UsageSpoolRecord(
        run_id=RUN_ID,
        provider_response_id="resp-1",
        claim_proof=PROOF,
        captured_at=captured_at,
        draft_payload=draft_payload,
    )


def test_select_preferred_prefers_the_incoming_record_when_none_exists() -> None:
    """No existing record leaves the incoming record as the preferred one."""
    incoming = _record(captured_at=EARLY)

    assert select_preferred(None, incoming) is incoming, "incoming must win"


def test_select_preferred_prefers_a_selected_snapshot_over_none() -> None:
    """A snapshot-bearing record outranks an earlier snapshot-less record."""
    provisional = _record(captured_at=LATE)
    selected = _record(captured_at=EARLY, snapshot=SNAPSHOT)

    assert select_preferred(provisional, selected) is selected, "snapshot wins"
    assert select_preferred(selected, provisional) is selected, "snapshot stays"


def test_select_preferred_prefers_the_later_instant_without_snapshot_change() -> None:
    """Between comparable records, the later captured instant wins."""
    earlier = _record(captured_at=EARLY, snapshot=SNAPSHOT)
    later = _record(captured_at=LATE, snapshot=SNAPSHOT)

    assert select_preferred(earlier, later) is later, "later wins"
    assert select_preferred(later, earlier) is later, "later stays"


def test_select_preferred_prefers_the_incoming_record_on_an_equal_instant() -> None:
    """An equal-instant incoming record replaces the existing one."""
    existing = _record(captured_at=EARLY, snapshot=SNAPSHOT)
    incoming = _record(captured_at=EARLY, snapshot=SNAPSHOT)

    assert select_preferred(existing, incoming) is incoming, "incoming wins ties"


def _payload(record: UsageSpoolRecord) -> dict[str, object]:
    """Encode *record* the way the spool checkpoint stores it."""
    return {
        "run_id": str(record.run_id),
        "provider_response_id": record.provider_response_id,
        "claim_proof": (
            None if record.claim_proof is None else str(record.claim_proof)
        ),
        "captured_at": record.captured_at.isoformat(),
        "draft_payload": record.draft_payload,
    }


def test_payload_covers_is_true_only_when_the_existing_row_dominates() -> None:
    """A suspended payload covers a record the merge policy would not replace."""
    later_snapshot = _record(captured_at=LATE, snapshot=SNAPSHOT)
    earlier_snapshot = _record(captured_at=EARLY, snapshot=SNAPSHOT)
    provisional = _record(captured_at=LATE)

    assert payload_covers(_payload(later_snapshot), earlier_snapshot) is True, (
        "later snapshot covers"
    )
    assert payload_covers(_payload(earlier_snapshot), later_snapshot) is False, (
        "earlier snapshot is replaced"
    )
    assert payload_covers(_payload(later_snapshot), provisional) is True, (
        "snapshot covers provisional"
    )
    assert payload_covers(_payload(provisional), later_snapshot) is False, (
        "provisional is replaced"
    )
    assert payload_covers(_payload(later_snapshot), later_snapshot) is True, (
        "equal snapshot covers"
    )
    assert payload_covers("not-a-payload", later_snapshot) is False, (
        "malformed payload is ignored"
    )

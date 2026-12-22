"""Read generation-run events and close observation iterators for recovery."""

import typing as typ

from episodic.canonical.generation_run_ports import EventSeq

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import uuid

    from episodic.canonical.domain import GenerationEvent
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

_EVENT_PAGE_SIZE = 100


async def draft_generated_events(
    uow: CanonicalUnitOfWork,
    run_id: uuid.UUID,
) -> list[GenerationEvent]:
    """Read every ``draft.generated`` event for one run."""
    draft_events: list[GenerationEvent] = []
    after_seq: EventSeq | None = None
    while True:
        events = await uow.generation_runs.list_events(
            run_id,
            after_seq=after_seq,
            limit=_EVENT_PAGE_SIZE,
        )
        draft_events.extend(e for e in events if e.kind == "draft.generated")
        if len(events) < _EVENT_PAGE_SIZE:
            return draft_events
        after_seq = EventSeq(events[-1].seq)


async def close_async_iterator(iterator: cabc.AsyncIterator[object]) -> None:
    """Close an async iterator when it exposes ``aclose``."""
    aclose = getattr(iterator, "aclose", None)
    if callable(aclose):
        await typ.cast("cabc.Callable[[], cabc.Awaitable[None]]", aclose)()


__all__ = ["close_async_iterator", "draft_generated_events"]

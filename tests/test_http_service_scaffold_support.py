"""Shared test doubles for HTTP service scaffold tests."""

import asyncio
import collections.abc as cabc
import typing as typ

if typ.TYPE_CHECKING:
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork

type ASGIMessage = cabc.MutableMapping[str, object]
type ASGIReceive = cabc.Callable[[], cabc.Awaitable[ASGIMessage]]
type ASGISend = cabc.Callable[[ASGIMessage], cabc.Awaitable[None]]
type ASGIApp = cabc.Callable[
    [ASGIMessage, ASGIReceive, ASGISend],
    cabc.Awaitable[None],
]


class LifespanEvent(typ.TypedDict):
    """ASGI lifespan event carrying a mandatory type key."""

    type: str


class UnexpectedUnitOfWork:
    """Fail fast if a health endpoint tries to open a canonical unit of work."""

    async def __aenter__(self) -> UnexpectedUnitOfWork:
        """Reject accidental unit-of-work entry from health checks."""
        msg = "Health endpoints should not open a canonical unit of work."
        raise AssertionError(msg)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: object | None,
    ) -> None:
        """Discard exception details because entry should fail first."""
        del exc_type, exc, traceback


def unexpected_uow_factory() -> CanonicalUnitOfWork:
    """Build a unit of work that should never be used by health probes."""
    return typ.cast("CanonicalUnitOfWork", UnexpectedUnitOfWork())


async def run_asgi_lifespan(
    app: ASGIApp,
    event_sequence: tuple[LifespanEvent, ...],
) -> list[LifespanEvent]:
    """Simulate ASGI lifespan protocol for testing shutdown/startup hooks."""
    import collections.abc as cabc

    sent_events: list[LifespanEvent] = []
    receive_queue = asyncio.Queue[cabc.MutableMapping[str, typ.Any]]()
    for event in event_sequence:
        await receive_queue.put(
            typ.cast("cabc.MutableMapping[str, typ.Any]", event),
        )

    async def receive() -> cabc.MutableMapping[str, typ.Any]:
        """Return the next queued lifespan event.

        Returns
        -------
        cabc.MutableMapping[str, typ.Any]
            The next event from the receive queue.
        """
        return await receive_queue.get()

    async def send(message: cabc.MutableMapping[str, typ.Any]) -> None:
        """Record the type of a sent lifespan message."""
        message_type = message["type"]
        assert isinstance(message_type, str), (
            f"ASGI message type must be a string, got {type(message_type).__name__}."
        )
        sent_events.append(LifespanEvent(type=message_type))
        if message_type in {"lifespan.startup.failed", "lifespan.shutdown.failed"}:
            detail = str(message.get("message", message_type))
            raise RuntimeError(detail)
        await asyncio.sleep(0)

    try:
        await asyncio.wait_for(
            app(
                {
                    "type": "lifespan",
                    "asgi": {"spec_version": "2.0", "version": "3.0"},
                },
                receive,
                send,
            ),
            timeout=5.0,
        )
    except TimeoutError as exc:
        msg = "ASGI lifespan simulation timed out."
        raise AssertionError(msg) from exc

    return sent_events

"""Property tests for the ``operation_span`` outcome envelope."""

import asyncio

import pytest
from hypothesis import given
from hypothesis import strategies as st

from episodic.observability import RecordingTracer, operation_span


class _Abort(BaseException):
    """An escaping error that is not an ``Exception`` subclass."""


_ERRORS = st.sampled_from([
    asyncio.CancelledError,
    _Abort,
    Exception,
    KeyError,
    OSError,
    RuntimeError,
    StopIteration,
    ValueError,
])
_OUTCOMES = st.text(min_size=1)


def _raise_inside_span(
    tracer: RecordingTracer, error: BaseException, caller_outcome: str | None
) -> None:
    """Raise ``error`` from a span, after setting any caller outcome."""
    with operation_span(tracer, "example.run") as span:
        if caller_outcome is not None:
            span.set_attribute("outcome", caller_outcome)
        raise error


@pytest.mark.hypothesis
@given(error_type=_ERRORS, caller_outcome=st.none() | _OUTCOMES)
def test_escaping_error_closes_the_span_and_propagates(
    error_type: type[BaseException],
    caller_outcome: str | None,
) -> None:
    """Property: cancellation wins; other errors keep any outcome already set."""
    tracer = RecordingTracer()
    error = error_type("boom")

    with pytest.raises(error_type) as raised:
        _raise_inside_span(tracer, error, caller_outcome)

    if error_type is asyncio.CancelledError:
        expected = "cancelled"
    else:
        expected = "failed" if caller_outcome is None else caller_outcome
    assert raised.value is error, "the exception must propagate unchanged"
    assert tracer.spans[0].is_completed, "expected a closed span"
    assert tracer.spans[0].attributes == {
        "operation": "example.run",
        "outcome": expected,
    }, "expected a bounded outcome for the escaping error"


@pytest.mark.asyncio
async def test_concurrent_spans_keep_their_own_parents() -> None:
    """A span opened in one task never becomes the parent of another task's."""
    tracer = RecordingTracer()
    both_open = asyncio.Barrier(2)

    async def run(name: str) -> None:
        """Open a child span while the other task's outer span is open."""
        with operation_span(tracer, name):
            await both_open.wait()
            with operation_span(tracer, f"{name}.child"):
                await both_open.wait()

    await asyncio.gather(run("first"), run("second"))

    expected_parents = {
        "first": None,
        "second": None,
        "first.child": "first",
        "second.child": "second",
    }
    parents = {span.name: span.parent and span.parent.name for span in tracer.spans}
    assert parents == expected_parents, "expected each child inside its own task's span"


@pytest.mark.hypothesis
@given(outcome=_OUTCOMES)
def test_caller_outcome_survives_a_normal_exit(outcome: str) -> None:
    """Property: the envelope never overwrites a completed operation's outcome."""
    tracer = RecordingTracer()

    with operation_span(tracer, "example.run") as span:
        span.set_attribute("outcome", outcome)

    assert tracer.spans[0].is_completed, "expected a closed span"
    assert tracer.spans[0].attributes["outcome"] == outcome, (
        "expected the caller's outcome"
    )

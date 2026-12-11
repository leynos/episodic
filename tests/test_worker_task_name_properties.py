"""Property-based checks for the Celery worker task-name contract.

Hypothesis exercises ``_validate_task_name`` in
:mod:`episodic.worker.topology` over arbitrary Unicode, generated valid
dotted names, and non-string inputs. The properties also check that
``WorkerTopology.task_routes`` accepts exactly the names the validator
accepts, using ``DEFAULT_WORKER_TOPOLOGY``. Example-based coverage lives
in ``tests/test_worker_routing_contract.py``.
"""

import re
import typing as typ

import pytest
from hypothesis import given
from hypothesis import strategies as st

from episodic.worker.topology import (
    DEFAULT_WORKER_TOPOLOGY,
    WorkloadClass,
    _validate_task_name,
)

_TASK_NAME = re.compile(r"[^.\s]+(?:\.[^.\s]+)+")
# The bare characters() alphabet includes surrogate code points; the default
# text() alphabet excludes them because they are invalid UTF-8.
_ANY_TEXT = st.text(st.characters())
_VALID_PARTS = st.text(st.characters(exclude_characters="."), min_size=1).filter(
    lambda part: not any(map(str.isspace, part))
)


def _is_valid_task_name(name: str) -> bool:
    """Return whether the production validator accepts a task name."""
    try:
        _validate_task_name(name)
    except ValueError:
        return False
    return True


@given(_ANY_TEXT)
def test_task_name_acceptance_matches_dotted_name_grammar(name: str) -> None:
    """Validate arbitrary Unicode against the dotted-name grammar."""
    if _TASK_NAME.fullmatch(name) is None:
        with pytest.raises(ValueError, match="non-empty dotted names"):
            _validate_task_name(name)
    else:
        _validate_task_name(name)


@given(st.lists(_VALID_PARTS, min_size=2))
def test_task_name_accepts_generated_dotted_names(parts: list[str]) -> None:
    """Exercise the valid side with deliberately constructed names."""
    _validate_task_name(".".join(parts))


@given(st.lists(_VALID_PARTS, min_size=2))
def test_task_routes_accept_generated_dotted_names(parts: list[str]) -> None:
    """Route deliberately constructed valid dotted names every run."""
    name = ".".join(parts)
    routes = DEFAULT_WORKER_TOPOLOGY.task_routes({name: WorkloadClass.IO_BOUND})
    assert set(routes) == {name}, (
        f"task routes should contain the generated name {name!r}"
    )


@given(st.none() | st.booleans() | st.integers() | st.binary())
def test_task_name_rejects_non_strings(value: object) -> None:
    """Reject non-string values before applying string operations."""
    with pytest.raises(TypeError, match="non-empty dotted names"):
        _validate_task_name(typ.cast("str", value))


@given(_ANY_TEXT)
def test_task_routes_accept_exactly_validated_task_names(name: str) -> None:
    """Route a task name exactly when the task-name validator accepts it."""
    task_workloads = {name: WorkloadClass.IO_BOUND}
    if _is_valid_task_name(name):
        routes = DEFAULT_WORKER_TOPOLOGY.task_routes(task_workloads)
        assert set(routes) == {name}, (
            f"task routes should contain the validated name {name!r}"
        )
    else:
        with pytest.raises(ValueError, match="non-empty dotted names"):
            DEFAULT_WORKER_TOPOLOGY.task_routes(task_workloads)

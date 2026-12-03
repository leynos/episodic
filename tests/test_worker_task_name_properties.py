"""Check the worker task-name contract over generated names and types."""

import re
import typing as typ

import pytest
from hypothesis import given
from hypothesis import strategies as st

from episodic.worker.topology import _validate_task_name

_TASK_NAME = re.compile(r"[^.\s]+(?:\.[^.\s]+)+")
_VALID_PARTS = st.text(st.characters(exclude_characters="."), min_size=1).filter(
    lambda part: not any(map(str.isspace, part))
)


@given(st.text())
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


@given(st.none() | st.booleans() | st.integers() | st.binary())
def test_task_name_rejects_non_strings(value: object) -> None:
    """Reject non-string values before applying string operations."""
    with pytest.raises(TypeError, match="non-empty dotted names"):
        _validate_task_name(typ.cast("str", value))

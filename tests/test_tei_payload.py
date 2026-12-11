"""Pin the type mismatch messages shared by TEI enrichment features."""

import re
import typing as typ

import pytest

from episodic.generation.tei_payload import require_payload_list, require_payload_object

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@pytest.mark.parametrize(
    ("validator", "message"),
    [
        (require_payload_object, "TEI payload field text must be an object."),
        (require_payload_list, "TEI payload field text must be a list."),
    ],
)
def test_payload_type_mismatch_message(
    validator: cabc.Callable[[object, str], object], message: str
) -> None:
    """Report the expected type and field path with the correct article."""
    with pytest.raises(ValueError, match=rf"^{re.escape(message)}\Z"):
        validator(1, "text")

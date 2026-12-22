"""Typed JSON field checks shared by generation-run request parsers.

The parsers distinguish an absent optional field from a present field of the
wrong JSON type: absence falls back to the documented default, while a present
`null`, list, or number is rejected with the field's validation envelope.
Keeping the rule and its check here lets each parser declare only the rules it
needs.
"""

import dataclasses as dc
import typing as typ

from episodic.api.errors import validation_error

if typ.TYPE_CHECKING:
    from episodic.api.types import JsonPayload


@dc.dataclass(frozen=True, slots=True)
class FieldRule[PresentT]:
    """Type and validation envelope for one optional request field."""

    expected_type: type[PresentT]
    message: str
    constraint: str


def present_field[PresentT](
    payload: JsonPayload,
    field_name: str,
    rule: FieldRule[PresentT],
) -> PresentT | None:
    """Return a present field after checking its rule's JSON type.

    Parameters
    ----------
    payload : JsonPayload
        Parsed request body.
    field_name : str
        Key to look up in the payload.
    rule : FieldRule
        Expected JSON type and the validation envelope to raise when it does
        not match.

    Returns
    -------
    PresentT | None
        The field value when the key is present and its type matches, or
        ``None`` when the key is absent.

    Raises
    ------
    falcon.HTTPBadRequest
        If the key is present and its value does not match the rule's type.
    """  # ruff: ignore[undocumented-raised-exception, extraneous-docstring-exception]  # validation_error returns this concrete Falcon exception.
    if field_name not in payload:
        return None
    value = payload[field_name]
    if not isinstance(value, rule.expected_type):
        raise validation_error(
            rule.message,
            field=field_name,
            constraint=rule.constraint,
        )
    return value

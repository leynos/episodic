"""Strict JSON and YAML decoding for discovered pricing documents.

Discovered OpenAPI and SLA4OAI documents cross a trust boundary. Their
decoders therefore accept only the YAML 1.2 core scalar subset and reject
everything that could make two readings of one document disagree: anchors and
aliases, explicit tags, non-string mapping keys, duplicate keys, NUL
characters, a byte-order mark, and non-finite numbers.
"""

import decimal
import json
import re
import typing as typ

import yaml
import yaml.events
import yaml.resolver

from ._yaml_loader import _UniqueKeyLoader

__all__ = [
    "PricingDocumentDecodeError",
    "decode_document",
    "decode_json",
    "decode_yaml",
    "parse_media_type",
]

_JSON_MEDIA_TYPES = frozenset({
    "application/json",
    "application/openapi+json",
    "application/vnd.oai.openapi+json",
})
_YAML_MEDIA_TYPES = frozenset({
    "application/yaml",
    "application/x-yaml",
    "text/yaml",
    "application/openapi+yaml",
    "application/vnd.oai.openapi",
})
_NON_FINITE_TOKENS = frozenset({
    ".inf",
    "+.inf",
    "-.inf",
    ".nan",
    "+.nan",
    "-.nan",
})
_NULL_TAG = "tag:yaml.org,2002:null"
_BOOL_TAG = "tag:yaml.org,2002:bool"
_INT_TAG = "tag:yaml.org,2002:int"
_FLOAT_TAG = "tag:yaml.org,2002:float"
_NULL_PATTERN = re.compile(r"^(?:~|null|)$")
_BOOL_PATTERN = re.compile(r"^(?:true|false)$")
_INT_PATTERN = re.compile(r"^[-+]?[0-9]+$")
_FLOAT_PATTERN = re.compile(
    r"^(?:"
    r"[-+]?(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?"
    r"|[-+]?[0-9]+[eE][-+]?[0-9]+"
    r"|[-+]?\.(?:inf|Inf|INF)"
    r"|\.(?:nan|NaN|NAN)"
    r")$"
)


class PricingDocumentDecodeError(ValueError):
    """Raised when a discovered pricing document cannot be decoded strictly."""


def _prepare_text(document: bytes | str) -> str:
    """Return strict UTF-8 text without a BOM or NUL character."""
    match document:
        case bytes():
            try:
                text = document.decode("utf-8")
            except UnicodeDecodeError as exc:
                msg = f"document is not valid UTF-8: {exc}"
                raise PricingDocumentDecodeError(msg) from exc
        case str():
            text = document
        case _:
            msg = "document must be bytes or text."
            raise PricingDocumentDecodeError(msg)
    if text.startswith("﻿"):
        msg = "document must not start with a byte-order mark."
        raise PricingDocumentDecodeError(msg)
    if "\x00" in text:
        msg = "document must not contain NUL characters."
        raise PricingDocumentDecodeError(msg)
    return text


def _require_media_type_text(media_type: object) -> str:
    """Return a non-empty media-type string or refuse it."""
    if not isinstance(media_type, str) or not media_type.strip():
        msg = "media type must be a non-empty string."
        raise PricingDocumentDecodeError(msg)
    return media_type


def _validate_media_parameter(parameter: str) -> None:
    """Accept only a UTF-8 charset parameter."""
    name, separator, value = parameter.partition("=")
    if not separator or name.strip().lower() != "charset":
        msg = f"unsupported media-type parameter {parameter!r}."
        raise PricingDocumentDecodeError(msg)
    charset = value.strip().strip('"').lower()
    if charset != "utf-8":
        msg = f"unsupported charset {charset!r}; only UTF-8 is accepted."
        raise PricingDocumentDecodeError(msg)


def _validate_media_parameters(parts: list[str]) -> None:
    """Validate every parameter after the media-type essence."""
    for parameter in parts[1:]:
        _validate_media_parameter(parameter)


def _media_essence(media_type: str) -> str:
    """Return the lower-case media type essence after validating parameters."""
    parts = [part.strip() for part in media_type.split(";")]
    _validate_media_parameters(parts)
    return parts[0].lower()


def _decoder_for_essence(essence: str) -> tuple[str, bool]:
    """Map a bare media type to its decoder or refuse it."""
    if essence in _JSON_MEDIA_TYPES:
        return essence, True
    if essence in _YAML_MEDIA_TYPES:
        return essence, False
    msg = f"unsupported media type {essence!r}."
    raise PricingDocumentDecodeError(msg)


def parse_media_type(media_type: str) -> tuple[str, bool]:
    """Return the bare media type and whether it selects the JSON decoder.

    Parameters
    ----------
    media_type : str
        Declared media type, optionally carrying a UTF-8 ``charset``.

    Returns
    -------
    tuple[str, bool]
        Bare lower-case media type and whether it is JSON.

    Raises
    ------
    PricingDocumentDecodeError
        If the media type or one of its parameters is unsupported.
    """  # ruff: ignore[docstring-extraneous-exception]  # Raised by helpers.
    essence = _media_essence(_require_media_type_text(media_type))
    return _decoder_for_essence(essence)


def _reject_json_constant(token: str) -> typ.NoReturn:
    """Reject a non-finite JSON constant."""
    msg = f"non-finite JSON number {token!r} is not allowed."
    raise PricingDocumentDecodeError(msg)


def _unique_json_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Build one JSON object, refusing duplicate keys."""
    mapping: dict[str, object] = {}
    for key, value in pairs:
        if key in mapping:
            msg = f"duplicate JSON key {key!r}."
            raise PricingDocumentDecodeError(msg)
        mapping[key] = value
    return mapping


def decode_json(document: bytes | str) -> object:
    """Decode one JSON document strictly.

    Parameters
    ----------
    document : bytes or str
        UTF-8 JSON text without a byte-order mark or NUL characters.

    Returns
    -------
    object
        Decoded JSON value, with finite numbers as ``int`` or ``Decimal``.

    Raises
    ------
    PricingDocumentDecodeError
        If the document is not strict UTF-8 JSON, repeats an object key, or
        carries a non-finite number.
    """
    text = _prepare_text(document)
    try:
        return json.loads(
            text,
            parse_float=decimal.Decimal,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_unique_json_pairs,
        )
    except PricingDocumentDecodeError:
        raise
    except (ValueError, RecursionError) as exc:
        msg = f"invalid JSON document: {exc}"
        raise PricingDocumentDecodeError(msg) from exc


def _construct_strict_null(_: _UniqueKeyLoader, _node: yaml.ScalarNode) -> None:
    """Construct a null scalar."""
    return


def _construct_strict_bool(loader: _UniqueKeyLoader, node: yaml.ScalarNode) -> bool:
    """Construct a lower-case boolean scalar."""
    return loader.construct_scalar(node) == "true"


def _construct_strict_int(loader: _UniqueKeyLoader, node: yaml.ScalarNode) -> int:
    """Construct a decimal integer without YAML 1.1 octal rules."""
    value = loader.construct_scalar(node)
    try:
        return int(value, 10)
    except ValueError as exc:
        msg = f"invalid decimal integer {value!r}: {exc}"
        raise PricingDocumentDecodeError(msg) from exc


def _reject_non_finite_yaml_number(value: str) -> None:
    """Refuse a YAML token naming infinity or NaN."""
    if value.lower() in _NON_FINITE_TOKENS:
        msg = f"non-finite YAML number {value!r} is not allowed."
        raise PricingDocumentDecodeError(msg)


def _parse_decimal_number(value: str) -> decimal.Decimal:
    """Parse one decimal scalar, translating syntax errors to decode errors."""
    try:
        return decimal.Decimal(value)
    except decimal.InvalidOperation as exc:
        msg = f"invalid decimal number {value!r}: {exc}"
        raise PricingDocumentDecodeError(msg) from exc


def _construct_strict_float(
    loader: _UniqueKeyLoader, node: yaml.ScalarNode
) -> decimal.Decimal:
    """Construct a finite decimal from a YAML float scalar."""
    value = loader.construct_scalar(node)
    _reject_non_finite_yaml_number(value)
    number = _parse_decimal_number(value)
    if not number.is_finite():
        msg = f"non-finite YAML number {value!r} is not allowed."
        raise PricingDocumentDecodeError(msg)
    return number


def _construct_strict_mapping(
    loader: _UniqueKeyLoader,
    node: yaml.MappingNode,
    *,
    deep: bool = False,
) -> dict[str, object]:
    """Build a string-keyed mapping, refusing duplicates and non-strings."""
    mapping: dict[str, object] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if type(key) is not str:
            msg = f"YAML mapping key {key!r} must be a string."
            raise PricingDocumentDecodeError(msg)
        if key in mapping:
            msg = f"duplicate YAML key {key!r}."
            raise PricingDocumentDecodeError(msg)
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


class _StrictYamlLoader(_UniqueKeyLoader):
    """YAML loader restricted to the finite subset pricing documents use."""

    yaml_implicit_resolvers: dict[object, list[tuple[str, re.Pattern[str]]]] = {}  # ruff: ignore[mutable-class-default]  # PyYAML copies and mutates this class registry in add_implicit_resolver.

    def compose_node(self, parent: object, index: object) -> object:
        """Reject aliases, anchors, and explicit tags before composing."""
        event = self.peek_event()
        if isinstance(event, yaml.events.AliasEvent):
            msg = "YAML aliases are not allowed."
            raise PricingDocumentDecodeError(msg)
        if getattr(event, "anchor", None) is not None:
            msg = "YAML anchors are not allowed."
            raise PricingDocumentDecodeError(msg)
        if getattr(event, "tag", None) is not None:
            msg = f"explicit YAML tag {event.tag!r} is not allowed."
            raise PricingDocumentDecodeError(msg)
        return super().compose_node(parent, index)


_StrictYamlLoader.add_implicit_resolver(_NULL_TAG, _NULL_PATTERN, ["", "~", "n"])
_StrictYamlLoader.add_implicit_resolver(_BOOL_TAG, _BOOL_PATTERN, ["t", "f"])
_StrictYamlLoader.add_implicit_resolver(_INT_TAG, _INT_PATTERN, list("0123456789+-"))
_StrictYamlLoader.add_implicit_resolver(
    _FLOAT_TAG, _FLOAT_PATTERN, list("0123456789+-.")
)
_StrictYamlLoader.add_constructor(_NULL_TAG, _construct_strict_null)
_StrictYamlLoader.add_constructor(_BOOL_TAG, _construct_strict_bool)
_StrictYamlLoader.add_constructor(_INT_TAG, _construct_strict_int)
_StrictYamlLoader.add_constructor(_FLOAT_TAG, _construct_strict_float)
_StrictYamlLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_strict_mapping,
)


def decode_yaml(document: bytes | str) -> object:
    """Decode one YAML document strictly.

    Parameters
    ----------
    document : bytes or str
        Strict UTF-8 YAML text without a byte-order mark or NUL character.

    Returns
    -------
    object
        Decoded YAML value. Plain scalars resolve only to null, lower-case
        booleans, decimal integers, and finite ``Decimal`` floats; everything
        else stays a string.

    Raises
    ------
    PricingDocumentDecodeError
        If the document uses syntax outside the strict subset or cannot be
        decoded.
    """
    text = _prepare_text(document)
    try:
        loader = _StrictYamlLoader(text)
    except yaml.YAMLError as exc:
        msg = f"invalid YAML document: {exc}"
        raise PricingDocumentDecodeError(msg) from exc
    try:
        return loader.get_single_data()
    except PricingDocumentDecodeError:
        raise
    except (yaml.YAMLError, ValueError, decimal.DecimalException) as exc:
        msg = f"invalid YAML document: {exc}"
        raise PricingDocumentDecodeError(msg) from exc
    finally:
        loader.dispose()


def decode_document(document: bytes | str, media_type: str) -> dict[str, object]:
    """Decode one discovered document whose root must be a mapping.

    Parameters
    ----------
    document : bytes or str
        Strict UTF-8 document text.
    media_type : str
        Declared media type, optionally carrying a UTF-8 ``charset``.

    Returns
    -------
    dict[str, object]
        Decoded string-keyed root mapping.

    Raises
    ------
    PricingDocumentDecodeError
        If the media type is unsupported, the text is invalid, or the root is
        not a mapping.
    """
    _, is_json = parse_media_type(media_type)
    decoded = decode_json(document) if is_json else decode_yaml(document)
    if not isinstance(decoded, dict):
        msg = "pricing document root must be a mapping."
        raise PricingDocumentDecodeError(msg)
    return typ.cast("dict[str, object]", decoded)

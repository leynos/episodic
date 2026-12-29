"""Replay pickle-protocol reduction tuples without importing ``pickle``.

Repository path rules prohibit importing ``pickle`` in tests. This module
replays the ``__reduce_ex__``, ``__newobj__``, and ``__setstate__`` hooks that
protocols 0 to 5 emit, resolving every class and bound callable named by a
reduction through its importable module and ``qualname``.
:mod:`test_speech_value_semantics` imports it to replay timestamp-bearing
values across protocols 0 to 5.
"""

import importlib
import types
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

ATOMS = (str, bytes, int, float, bool, type(None))
REDUCTION_PROTOCOLS = range(6)
LOCAL_PART = "<locals>"
_NOT_A_COLLECTION = object()
_MIN_REDUCTION_LENGTH = 2
_MAX_REDUCTION_LENGTH = 5
_STATE_INDEX = 2
_STREAM_INDEX = 3


def rebuild_reduction(value: object, protocol: int) -> object:
    """Rebuild *value* from the reduction tuple for *protocol*."""
    if type(value) in ATOMS:
        return value
    if isinstance(value, type):
        return _resolve_reference(value)
    collection = _rebuild_collection(value, protocol)
    if collection is not _NOT_A_COLLECTION:
        return collection
    return _rebuild_object(value, protocol)


def _resolve_reference(reference: object) -> object:
    """Resolve *reference* through its importable module and qualname."""
    match reference:
        case types.BuiltinMethodType() | types.MethodType():
            owner = reference.__self__
            name = reference.__name__
            assert isinstance(owner, type), f"{reference!r} is bound to a type."
        case _:
            owner = reference
            name = None
    qualname = getattr(owner, "__qualname__", "")
    assert LOCAL_PART not in qualname, f"{reference!r} is locally defined."
    module_name = getattr(owner, "__module__", None)
    assert isinstance(module_name, str), f"{owner!r} is not importably named."
    resolved: object = importlib.import_module(module_name)
    for part in qualname.split("."):
        resolved = getattr(resolved, part)
    if name is not None:
        resolved = getattr(resolved, name)
        assert resolved == reference, f"{reference!r} resolves to itself."
    else:
        assert resolved is reference, f"{reference!r} resolves to itself."
    return reference


def _rebuild_collection(value: object, protocol: int) -> object:
    """Rebuild a tuple, list, or dict, or return the not-a-collection marker."""
    match value:
        case tuple():
            return tuple(rebuild_reduction(item, protocol) for item in value)
        case list():
            return [rebuild_reduction(item, protocol) for item in value]
        case dict():
            return {
                rebuild_reduction(key, protocol): rebuild_reduction(item, protocol)
                for key, item in value.items()
            }
    return _NOT_A_COLLECTION


def _rebuild_object(value: object, protocol: int) -> object:
    """Rebuild a non-collection object from its reduction tuple."""
    reduction = typ.cast("tuple[object, ...]", value.__reduce_ex__(protocol))
    assert _MIN_REDUCTION_LENGTH <= len(reduction) <= _MAX_REDUCTION_LENGTH, (
        f"{type(value).__name__} emits a standard reduction tuple."
    )
    function = typ.cast(
        "cabc.Callable[..., object]",
        _resolve_reference(reduction[0]),
    )
    args = typ.cast("tuple[object, ...]", reduction[1])
    restored = function(
        *(rebuild_reduction(arg, protocol) for arg in args),
    )
    if len(reduction) > _STATE_INDEX and reduction[_STATE_INDEX] is not None:
        _apply_state(
            restored,
            rebuild_reduction(reduction[_STATE_INDEX], protocol),
        )
    assert all(item is None for item in reduction[_STREAM_INDEX:]), (
        "No value reduction uses list or dict item streams."
    )
    return restored


def _apply_state(restored: object, state: object) -> None:
    """Apply *state* to a freshly reduced object."""
    setter = getattr(restored, "__setstate__", None)
    if setter is not None:
        setter(state)
        return
    assert isinstance(state, dict), (
        f"{type(restored).__name__} restores through a dict or __setstate__."
    )
    vars(restored).update(typ.cast("dict[str, object]", state))

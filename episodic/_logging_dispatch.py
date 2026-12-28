"""Private dispatch helpers used by the logging port.

``episodic.logging`` is the public port; this module holds the compatibility
dispatch helpers it calls after formatting a record. It chooses between a
backend's convenience method and generic ``log`` fallback without importing the
standard-library logging module, and leaves the resolved level name to the
port. Structured-event field splitting and exception-with-extra handling live
here for the same reason.
"""

import annotationlib
import inspect
import typing as typ

from episodic._logging_types import LogLevel, _LogCall

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def _method_rejects_logging_call(
    method: object,
    message: str,
    *,
    exc_info: object | None,
    extra: cabc.Mapping[str, object] | None = None,
) -> bool:
    """Return whether an inspectable method rejects the helper arguments."""
    if not callable(method):
        return False
    try:
        signature = inspect.signature(
            method,
            follow_wrapped=False,
            annotation_format=annotationlib.Format.STRING,
        )
    except (TypeError, ValueError):  # fmt: skip
        return False
    kwargs: dict[str, object] = {"exc_info": exc_info, "stack_info": False}
    if extra is not None:
        kwargs["extra"] = extra
    try:
        signature.bind(message, **kwargs)
    except TypeError:
        return True
    return False


class _BackendLogKwargs(typ.TypedDict, total=False):
    """Keyword arguments the logging port may forward to the backend."""

    exc_info: object | None
    stack_info: bool
    extra: cabc.Mapping[str, object]


class _DispatchContext(typ.NamedTuple):
    """Per-call state for retrying a rejected convenience emission."""

    backend: object
    method: object
    level: int
    level_name: str
    message: str
    exc_info: object | None
    extra: cabc.Mapping[str, object] | None
    kwargs: _BackendLogKwargs


class _RetryPlan(typ.NamedTuple):
    """Level and keyword arguments for a generic ``log`` fallback."""

    level: object
    kwargs: _BackendLogKwargs


def _call_generic_log(
    backend: object,
    level: object,
    message: str,
    kwargs: _BackendLogKwargs,
) -> bool:
    """Call the backend's generic ``log`` method when it is available."""
    log_method = getattr(backend, "log", None)
    if not callable(log_method):
        return False
    log_method(level, message, **kwargs)
    return True


def _format_message(template: str, args: tuple[object, ...]) -> str:
    """Format a log message template."""
    return template % args if args else template


def _call_exception_with_extra(
    backend: object,
    message: str,
    kwargs: cabc.Mapping[str, object],
    extra: cabc.Mapping[str, object],
) -> bool:
    """Emit an exception-level record through ``log`` with ``extra`` fields."""
    exception_kwargs = typ.cast("_BackendLogKwargs", dict(kwargs))
    exception_kwargs.pop("extra", None)
    exception_kwargs.setdefault("exc_info", True)
    exception_kwargs["extra"] = extra
    return _call_generic_log(backend, LogLevel.ERROR.value, message, exception_kwargs)


def _append_extra_fields(message: str, extra: cabc.Mapping[str, object]) -> str:
    """Append extra fields to a message when the backend cannot accept extra."""
    suffix = " ".join(f"{key}={value}" for key, value in extra.items())
    return f"{message} {suffix}" if suffix else message


def _retry_after_type_error(context: _DispatchContext) -> _RetryPlan | None:
    """Choose a generic ``log`` fallback after a signature-mismatch ``TypeError``."""
    if context.extra is not None and _method_rejects_logging_call(
        context.method,
        context.message,
        exc_info=context.exc_info,
        extra=context.extra,
    ):
        if not callable(getattr(context.backend, "log", None)):
            return None
        return _RetryPlan(context.level_name, context.kwargs)
    # Limit the DEBUG compatibility retry to signature mismatches so an
    # internal TypeError after emission cannot duplicate a record.
    if context.level_name != LogLevel.DEBUG or not _method_rejects_logging_call(
        context.method,
        context.message,
        exc_info=context.exc_info,
    ):
        return None
    if not callable(getattr(context.backend, "log", None)):
        return None
    return _RetryPlan(
        context.level,
        {"exc_info": context.exc_info, "stack_info": False},
    )


class _EventFields(typ.NamedTuple):
    """Backend keywords and serialized payload fields split from either source."""

    allowed_kwargs: dict[str, object]
    extra_fields: dict[str, object]


def _split_event_fields(fields: cabc.Mapping[str, object]) -> _EventFields:
    """Split event fields into backend keywords and serialized payload fields."""
    allowed_kwargs = {
        key: value for key, value in fields.items() if key in {"exc_info", "stack_info"}
    }
    extra_fields = {
        key: value for key, value in fields.items() if key not in allowed_kwargs
    }
    return _EventFields(allowed_kwargs, extra_fields)


def _emit_structured_exception(
    backend: object,
    message: str,
    allowed_kwargs: dict[str, object],
    extra: cabc.Mapping[str, object],
) -> str | None:
    """Emit an exception via generic ``log`` or return the inlined message."""
    if _call_exception_with_extra(backend, message, allowed_kwargs, extra):
        return None
    return _append_extra_fields(message, extra)


class _ConvenienceDispatch(typ.NamedTuple):
    """Prepared state for one convenience-method emission and its fallback."""

    backend: object
    log_call: _LogCall
    level_name: str
    message: str
    extra: cabc.Mapping[str, object] | None
    kwargs: _BackendLogKwargs


def _dispatch_convenience(dispatch: _ConvenienceDispatch) -> None:
    """Call one convenience method, falling back to generic ``log`` on mismatch."""
    backend = dispatch.backend
    try:
        method = getattr(backend, dispatch.log_call.convenience_method)
    except AttributeError:
        typ.cast("typ.Any", backend).log(
            dispatch.log_call.level, dispatch.message, **dispatch.kwargs
        )
        return
    try:
        method(dispatch.message, **dispatch.kwargs)
    except TypeError:
        retry_plan = _retry_after_type_error(
            _DispatchContext(
                backend,
                method,
                dispatch.log_call.level,
                dispatch.level_name,
                dispatch.message,
                dispatch.log_call.exc_info,
                dispatch.extra,
                dispatch.kwargs,
            )
        )
        if retry_plan is None:
            raise
    else:
        return
    _call_generic_log(backend, retry_plan.level, dispatch.message, retry_plan.kwargs)

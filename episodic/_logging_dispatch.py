"""Private dispatch helpers used by the logging port.

``episodic.logging`` is the public port; this module chooses each backend
handle's call strategy once from explicit signature inspection and invokes it
without catching backend errors. Structured-event field splitting and message
formatting live here for the same reason.
"""

import annotationlib
import dataclasses as dc
import inspect
import types
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic._logging_types import _LogCall

_CONVENIENCE_METHODS = ("debug", "info", "warning", "error", "exception", "critical")


class _BackendLogKwargs(typ.TypedDict, total=False):
    """Keyword arguments the logging port may forward to the backend."""

    exc_info: object | None
    stack_info: bool
    extra: cabc.Mapping[str, object]


def _call_signature(method: object) -> inspect.Signature | None:
    """Return a callable's signature with any bound ``self`` removed."""
    try:
        signature = inspect.signature(
            typ.cast("typ.Any", method),
            follow_wrapped=False,
            annotation_format=annotationlib.Format.STRING,
        )
    except (TypeError, ValueError):  # fmt: skip
        return None
    if not isinstance(method, types.BuiltinMethodType) or method.__self__ is None:
        return signature
    parameters = list(signature.parameters.values())
    if parameters and parameters[0].name in {"self", "cls"}:
        return signature.replace(parameters=parameters[1:])
    return signature


def _call_supported(
    method: object,
    *positional: object,
    include_extra: bool,
) -> bool | None:
    """Return whether *method* accepts the port call, or ``None`` if unclear."""
    if not callable(method):
        return False
    signature = _call_signature(method)
    if signature is None:
        return None
    kwargs: dict[str, object] = {"exc_info": None, "stack_info": False}
    if include_extra:
        kwargs["extra"] = {}
    try:
        signature.bind(*positional, **kwargs)
    except TypeError:
        return False
    return True


@dc.dataclass(frozen=True, slots=True)
class _MethodCapability:
    """Record whether a backend method supports port options and extra fields."""

    method: object | None
    supports_options: bool | None
    supports_extra: bool | None

    def accepts(self, *, has_extra: bool) -> bool:
        """Return whether this method is a safe primary call target."""
        if self.method is None:
            return False
        accepted = self.supports_extra if has_extra else self.supports_options
        return accepted is not False


@dc.dataclass(frozen=True, slots=True)
class _BackendStrategy:
    """Pre-selected call strategy for one backend logger."""

    backend: object
    methods: dict[str, _MethodCapability]
    generic_log: object | None
    generic_supports_options: bool | None
    generic_supports_extra: bool | None

    def emit_convenience(
        self,
        log_call: _LogCall,
        message: str,
        extra: cabc.Mapping[str, object] | None,
        level_name: str,
    ) -> None:
        """Dispatch one formatted record through the selected backend target."""
        if log_call.convenience_method == "exception" and extra is not None:
            base_kwargs: _BackendLogKwargs = {
                "exc_info": log_call.exc_info,
                "stack_info": False,
            }
            self._emit_exception_with_extra(message, base_kwargs, extra)
            return
        kwargs = self._convenience_kwargs(log_call.exc_info, extra)
        self._dispatch_convenience(log_call, message, kwargs, level_name)

    def _capability_for(self, method_name: str) -> _MethodCapability:
        """Return the selected capability or reject an unsupported method."""
        capability = self.methods.get(method_name)
        if capability is None:
            msg = f"unsupported logging method {method_name!r}"
            raise AttributeError(msg)
        return capability

    @staticmethod
    def _convenience_kwargs(
        exc_info: object | None,
        extra: cabc.Mapping[str, object] | None,
    ) -> _BackendLogKwargs:
        """Build backend keywords for one convenience logging call."""
        kwargs: _BackendLogKwargs = {
            "exc_info": exc_info,
            "stack_info": False,
        }
        if extra is not None:
            kwargs["extra"] = extra
        return kwargs

    def _dispatch_convenience(
        self,
        log_call: _LogCall,
        message: str,
        kwargs: _BackendLogKwargs,
        level_name: str,
    ) -> None:
        """Call the selected target or generic fallback without retrying."""
        capability = self._capability_for(log_call.convenience_method)
        has_extra = "extra" in kwargs
        if capability.accepts(has_extra=has_extra):
            _invoke_method(capability.method, message, kwargs)
            return
        if capability.method is None:
            self._call_generic(log_call.level, message, kwargs)
            return
        if not self._generic_accepts(has_extra=has_extra):
            _invoke_method(capability.method, message, kwargs)
            return
        generic_level: object = level_name if has_extra else log_call.level
        self._call_generic(generic_level, message, kwargs)

    def emit_event(
        self,
        level: str,
        message: str,
        allowed_kwargs: dict[str, object],
        extra: cabc.Mapping[str, object] | None,
    ) -> None:
        """Dispatch one structured event without a ``TypeError`` retry."""
        if level == "exception" and extra is not None:
            base_kwargs = typ.cast("_BackendLogKwargs", dict(allowed_kwargs))
            self._emit_exception_with_extra(message, base_kwargs, extra)
            return
        kwargs: dict[str, object] = dict(allowed_kwargs)
        method = self._event_method(level)
        if method is None:
            msg = f"logger has no {level} method"
            raise AttributeError(msg)
        if extra is not None and self._event_accepts_extra(level):
            kwargs["extra"] = extra
        typ.cast("typ.Any", method)(message, **kwargs)

    def _event_method(self, level: str) -> object | None:
        """Return the pre-inspected method for an event level, if known."""
        capability = self.methods.get(level)
        if capability is not None:
            return capability.method
        method = getattr(self.backend, level, None)
        return method if callable(method) else None

    def _event_accepts_extra(self, level: str) -> bool:
        """Return whether an event level's method can carry extra fields."""
        capability = self.methods.get(level)
        if capability is None:
            return True
        return capability.supports_extra is not False

    def _emit_exception_with_extra(
        self,
        message: str,
        base_kwargs: _BackendLogKwargs,
        extra: cabc.Mapping[str, object],
    ) -> None:
        """Emit an exception record while preserving the ambient mapping."""
        if self.generic_log is not None and self.generic_supports_extra is not False:
            kwargs = dict(base_kwargs)
            kwargs.setdefault("exc_info", True)
            kwargs["extra"] = extra
            self._call_generic("ERROR", message, typ.cast("_BackendLogKwargs", kwargs))
            return
        inlined = _append_extra_fields(message, extra)
        capability = self.methods["exception"]
        if capability.method is not None:
            _invoke_method(capability.method, inlined, base_kwargs)
            return
        if self.generic_log is not None:
            self._call_generic(
                "ERROR",
                inlined,
                typ.cast("_BackendLogKwargs", dict(base_kwargs)),
            )
            return
        msg = "logger has no exception method"
        raise AttributeError(msg)

    def _generic_accepts(self, *, has_extra: bool) -> bool:
        """Return whether the generic ``log`` method supports the requested call."""
        if self.generic_log is None:
            return False
        accepted = (
            self.generic_supports_extra if has_extra else self.generic_supports_options
        )
        return accepted is not False

    def _call_generic(
        self,
        level: object,
        message: str,
        kwargs: cabc.Mapping[str, object],
    ) -> None:
        """Invoke the backend's generic ``log`` method without a retry."""
        if self.generic_log is None:
            msg = "logger has no log method"
            raise AttributeError(msg)
        typ.cast("typ.Any", self.generic_log)(level, message, **kwargs)


def _invoke_method(
    method: object | None,
    message: str,
    kwargs: cabc.Mapping[str, object],
) -> None:
    """Invoke a convenience method and let its backend errors surface."""
    if method is None:
        msg = "logger has no convenience method"
        raise AttributeError(msg)
    typ.cast("typ.Any", method)(message, **kwargs)


def _select_backend_strategy(backend: object) -> _BackendStrategy:
    """Inspect a backend once and select its supported call strategy."""
    methods: dict[str, _MethodCapability] = {}
    for name in _CONVENIENCE_METHODS:
        method = getattr(backend, name, None)
        if not callable(method):
            method = None
        methods[name] = _MethodCapability(
            method=method,
            supports_options=(
                _call_supported(method, "message", include_extra=False)
                if method is not None
                else False
            ),
            supports_extra=(
                _call_supported(method, "message", include_extra=True)
                if method is not None
                else False
            ),
        )
    generic_log = getattr(backend, "log", None)
    if not callable(generic_log):
        generic_log = None
    generic_supports_options = (
        _call_supported(generic_log, "INFO", "message", include_extra=False)
        if generic_log is not None
        else False
    )
    generic_supports_extra = (
        _call_supported(generic_log, "INFO", "message", include_extra=True)
        if generic_log is not None
        else False
    )
    return _BackendStrategy(
        backend,
        methods,
        generic_log,
        generic_supports_options,
        generic_supports_extra,
    )


def _format_message(template: str, args: tuple[object, ...]) -> str:
    """Format a log message template."""
    return template % args if args else template


def _append_extra_fields(message: str, extra: cabc.Mapping[str, object]) -> str:
    """Append extra fields to a message when the backend cannot accept extra."""
    suffix = " ".join(f"{key}={value}" for key, value in extra.items())
    return f"{message} {suffix}" if suffix else message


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

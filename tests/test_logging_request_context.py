"""Tests for request-context attachment and formatting at the logging port."""

import threading
import typing as typ

import pytest

from episodic import logging as episodic_logging

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_CORRELATION_FIELD = "request_correlation_id"
_CORRELATION_ID = "0195f1d2-3c4b-7a8d-9e0f-112233445566"


@pytest.fixture(autouse=True)
def _restore_context_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Restore the process-wide context provider after each test."""
    from episodic._logging_types import _context_fields

    monkeypatch.setattr(_context_fields, "provider", _context_fields.provider)


class _RecordingLogger:
    """Capture every leveled backend call's message and keyword arguments."""

    def __init__(self) -> None:
        """Initialize empty call records."""
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    def __getattr__(self, name: str) -> cabc.Callable[..., None]:
        """Return a recorder for any supported level method."""
        if name not in {"debug", "info", "warning", "error", "exception"}:
            msg = f"unexpected logger method {name!r}"
            raise AttributeError(msg)

        def _record(message: str, /, **kwargs: object) -> None:
            """Record one leveled call."""
            self.calls.append((name, message, kwargs))

        return _record


class _StrictExceptionLogger:
    """Mimic femtologging's exception wrapper, which rejects ``extra``."""

    def __init__(self) -> None:
        """Initialize empty call records."""
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    def exception(
        self,
        message: str,
        /,
        *,
        exc_info: object | None = None,
        stack_info: bool = False,
    ) -> None:
        """Record an exception call that receives no extra keyword."""
        self.calls.append((
            "exception",
            message,
            {"exc_info": exc_info, "stack_info": stack_info},
        ))

    def log(self, level: object, message: str, /, **kwargs: object) -> None:
        """Record a generic-logger call."""
        self.calls.append(("log", message, {"level": level, **kwargs}))


class _EmitterCase(typ.NamedTuple):
    """One wrapper with formatted and plain templates and expected messages."""

    name: str
    wrapper: cabc.Callable[..., None]
    expected_level: str
    template: str
    args: tuple[object, ...]
    expected_message: str
    plain_template: str


_EMITTERS = tuple(
    _EmitterCase(
        name=name,
        wrapper=wrapper,
        expected_level=name,
        template=f"{name} %s",
        args=(number,),
        expected_message=f"{name} {number}",
        plain_template=f"{name} plain",
    )
    for name, wrapper, number in (
        ("debug", episodic_logging.log_debug, 1),
        ("info", episodic_logging.log_info, 2),
        ("warning", episodic_logging.log_warning, 3),
        ("error", episodic_logging.log_error, 4),
        ("exception", episodic_logging.log_exception, 5),
    )
)


def _handle(backend: object) -> episodic_logging.LoggerHandle:
    """Wrap a recording backend in a logging-port handle."""
    return episodic_logging.LoggerHandle(typ.cast("typ.Any", backend))


def _install_context_fields(
    monkeypatch: pytest.MonkeyPatch,
    provider: cabc.Callable[[], cabc.Mapping[str, str]] | None,
) -> None:
    """Configure the port with *provider* without touching backend state."""
    monkeypatch.setattr(episodic_logging, "basicConfig", _ignore_basic_config)
    episodic_logging.configure_logging("INFO", context_fields=provider)


def _ignore_basic_config(**kwargs: object) -> None:
    """Stand in for backend configuration in port unit tests."""
    del kwargs


def _emit_formatted_and_plain(
    case: _EmitterCase,
    logger: episodic_logging.LoggerHandle,
) -> None:
    """Emit both templates for one emitter case."""
    case.wrapper(logger, case.template, *case.args)
    case.wrapper(logger, case.plain_template)


@pytest.mark.parametrize("case", _EMITTERS, ids=[case.name for case in _EMITTERS])
def test_emitters_attach_provider_fields_when_present(
    monkeypatch: pytest.MonkeyPatch,
    case: _EmitterCase,
) -> None:
    """Every emitter passes the provider mapping as ``extra`` when present."""
    _install_context_fields(
        monkeypatch,
        lambda: {_CORRELATION_FIELD: _CORRELATION_ID},
    )
    backend = _RecordingLogger()
    logger = _handle(backend)

    _emit_formatted_and_plain(case, logger)

    assert len(backend.calls) == 2, "each emitter must call the backend once per call"
    levels = [level for level, _, _ in backend.calls]
    messages = [message for _, message, _ in backend.calls]
    assert levels == [case.expected_level, case.expected_level], (
        "each emitter must use its bound level"
    )
    assert messages == [case.expected_message, case.plain_template], (
        "templates with and without arguments must be formatted once"
    )
    for _, _, kwargs in backend.calls:
        assert kwargs.get("extra") == {_CORRELATION_FIELD: _CORRELATION_ID}, (
            "the provider mapping must be forwarded as extra"
        )


@pytest.mark.parametrize("case", _EMITTERS, ids=[case.name for case in _EMITTERS])
@pytest.mark.parametrize(
    "provider",
    [
        pytest.param(None, id="absent"),
        pytest.param(lambda: {}, id="empty"),
    ],
)
def test_emitters_omit_extra_when_provider_has_no_fields(
    monkeypatch: pytest.MonkeyPatch,
    case: _EmitterCase,
    provider: cabc.Callable[[], cabc.Mapping[str, str]] | None,
) -> None:
    """Without provider fields, no ``extra`` keyword reaches the backend."""
    _install_context_fields(monkeypatch, provider)
    backend = _RecordingLogger()
    logger = _handle(backend)

    _emit_formatted_and_plain(case, logger)

    assert len(backend.calls) == 2, "each emitter must call the backend once per call"
    for _, _, kwargs in backend.calls:
        assert "extra" not in kwargs, "records outside a request must stay unchanged"


@pytest.mark.parametrize(
    ("provider", "expected_method"),
    [
        pytest.param(
            lambda: {_CORRELATION_FIELD: _CORRELATION_ID},
            "log",
            id="with-provider",
        ),
        pytest.param(None, "exception", id="without-provider"),
    ],
)
def test_log_exception_retains_extra_on_strict_backend(
    monkeypatch: pytest.MonkeyPatch,
    provider: cabc.Callable[[], cabc.Mapping[str, str]] | None,
    expected_method: str,
) -> None:
    """An exception wrapper rejecting extra falls back to the generic logger."""
    _install_context_fields(monkeypatch, provider)
    backend = _StrictExceptionLogger()

    episodic_logging.log_exception(
        _handle(backend),
        "boom",
    )

    assert len(backend.calls) == 1, "the exception must be emitted once"
    method, message, kwargs = backend.calls[0]
    assert method == expected_method, "the backend entry point must match its surface"
    assert message == "boom", "the message must remain unchanged"
    assert kwargs.get("exc_info") is True, "the active exception must be attached"
    if provider is None:
        assert "extra" not in kwargs, "no extra may be passed without a provider"
        return
    assert kwargs.get("level") == "ERROR", "generic log must keep ERROR level"
    assert kwargs.get("extra") == {_CORRELATION_FIELD: _CORRELATION_ID}, (
        "the fallback must still attach the provider fields"
    )


def test_provider_is_called_on_the_producer_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The provider runs on the emitting thread, not later in a formatter."""
    provider_threads: list[int] = []

    def provider() -> dict[str, str]:
        """Record the thread that captured the ambient field."""
        provider_threads.append(threading.get_ident())
        return {_CORRELATION_FIELD: _CORRELATION_ID}

    _install_context_fields(monkeypatch, provider)
    backend = _RecordingLogger()
    logger = _handle(backend)
    emitting_threads: list[int] = []

    def emit() -> None:
        """Emit records from a separate producer thread."""
        emitting_threads.append(threading.get_ident())
        episodic_logging.log_info(logger, "first")
        episodic_logging.log_warning(logger, "second")

    thread = threading.Thread(target=emit)
    thread.start()
    thread.join()

    assert provider_threads == [emitting_threads[0]] * 2, (
        "the provider must run once per emission on the emitting thread"
    )
    assert all(
        kwargs.get("extra") == {_CORRELATION_FIELD: _CORRELATION_ID}
        for _, _, kwargs in backend.calls
    ), "each emitted record must capture the provider value at emit time"


def test_configure_logging_without_provider_clears_ambient_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconfiguring without a provider stops attaching fields."""
    _install_context_fields(
        monkeypatch,
        lambda: {_CORRELATION_FIELD: _CORRELATION_ID},
    )
    episodic_logging.configure_logging("INFO")
    backend = _RecordingLogger()

    episodic_logging.log_info(_handle(backend), "outside")

    assert "extra" not in backend.calls[0][2], (
        "configuration without a provider must disable ambient fields"
    )


def _use_event_backend(monkeypatch: pytest.MonkeyPatch) -> _RecordingLogger:
    """Install a recording event logger and return it."""
    backend = _RecordingLogger()
    monkeypatch.setattr(episodic_logging, "_event_log", backend)
    return backend


def test_log_event_attaches_provider_fields_when_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Structured events carry provider fields beside their JSON message."""
    _install_context_fields(
        monkeypatch,
        lambda: {_CORRELATION_FIELD: _CORRELATION_ID},
    )
    backend = _use_event_backend(monkeypatch)

    episodic_logging.log_event("info", "generation.started", workflow_id="w-1")

    assert len(backend.calls) == 1, "log_event must emit one record"
    _, message, kwargs = backend.calls[0]
    assert kwargs.get("extra") == {_CORRELATION_FIELD: _CORRELATION_ID}, (
        "log_event must pass the provider mapping as extra"
    )
    assert '"workflow_id": "w-1"' in message, "event fields must stay in the message"


def test_log_event_without_fields_attaches_provider_fields_when_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain event inside a request still carries the ambient field."""
    _install_context_fields(
        monkeypatch,
        lambda: {_CORRELATION_FIELD: _CORRELATION_ID},
    )
    backend = _use_event_backend(monkeypatch)

    episodic_logging.log_event("info", "generation.started")

    assert backend.calls == [
        (
            "info",
            "generation.started",
            {"extra": {_CORRELATION_FIELD: _CORRELATION_ID}},
        )
    ], "log_event must emit the plain message with the provider extra"


def test_log_event_keeps_domain_correlation_id_inside_the_json_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A domain correlation_id field must never be renamed or moved to extra."""
    _install_context_fields(
        monkeypatch,
        lambda: {_CORRELATION_FIELD: _CORRELATION_ID},
    )
    backend = _use_event_backend(monkeypatch)

    episodic_logging.log_event("info", "workflow.suspended", correlation_id="w-9")

    _, message, kwargs = backend.calls[0]
    assert '"correlation_id": "w-9"' in message, (
        "the domain correlation_id must stay in the JSON message"
    )
    assert kwargs.get("extra") == {_CORRELATION_FIELD: _CORRELATION_ID}, (
        "the ambient identifier must use the distinct request_correlation_id key"
    )
    assert _CORRELATION_FIELD not in message, (
        "the request identifier must not be duplicated in the JSON message"
    )


@pytest.mark.parametrize(
    "provider",
    [
        pytest.param(None, id="absent"),
        pytest.param(lambda: {}, id="empty"),
    ],
)
def test_log_event_omits_extra_when_provider_has_no_fields(
    monkeypatch: pytest.MonkeyPatch,
    provider: cabc.Callable[[], cabc.Mapping[str, str]] | None,
) -> None:
    """Structured events outside a request pass no extra keyword."""
    _install_context_fields(monkeypatch, provider)
    backend = _use_event_backend(monkeypatch)

    episodic_logging.log_event("info", "generation.started", workflow_id="w-1")
    episodic_logging.log_event("info", "generation.finished")

    assert len(backend.calls) == 2, "log_event must emit each event once"
    assert all("extra" not in kwargs for _, _, kwargs in backend.calls), (
        "no extra may be passed when the provider is absent or empty"
    )


def test_configured_formatter_renders_active_identifier(
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Real femtologging output carries the active identifier when configured."""
    import femtologging

    try:
        episodic_logging.configure_logging(
            "INFO",
            force=True,
            context_fields=lambda: {_CORRELATION_FIELD: _CORRELATION_ID},
        )
        logger = episodic_logging.get_logger("episodic.format.context")
        episodic_logging.log_info(logger, "inside %s", "request")
        femtologging.get_logger("episodic.format.context").flush_handlers()
        femtologging.get_logger("root").flush_handlers()
        captured = capfd.readouterr()
    finally:
        episodic_logging.configure_logging("INFO", force=True)

    expected_line = (
        "episodic.format.context [INFO] inside request "
        f"{_CORRELATION_FIELD}={_CORRELATION_ID}"
    )
    assert captured.err.splitlines() == [expected_line], captured.err

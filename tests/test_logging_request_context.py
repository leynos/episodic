"""Tests for request-context attachment and formatting at the logging port."""

import threading
import typing as typ

import pytest

from episodic import logging as episodic_logging
from tests.logging_support import (
    CORRELATION_FIELD,
    CORRELATION_ID,
    RecordingLogger,
    StrictExceptionLogger,
    handle,
    install_context_fields,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class _EmitterCase(typ.NamedTuple):
    """One wrapper with formatted and plain templates and expected messages."""

    name: str
    wrapper: cabc.Callable[..., None]
    template: str
    args: tuple[object, ...]
    expected_message: str
    plain_template: str


_EMITTERS = tuple(
    _EmitterCase(
        name=name,
        wrapper=wrapper,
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
    install_context_fields(
        monkeypatch,
        lambda: {CORRELATION_FIELD: CORRELATION_ID},
    )
    backend = RecordingLogger()
    logger = handle(
        backend,
        context_fields=lambda: {CORRELATION_FIELD: CORRELATION_ID},
    )

    _emit_formatted_and_plain(case, logger)

    assert len(backend.calls) == 2, "each emitter must call the backend once per call"
    methods = [method for method, _, _ in backend.calls]
    messages = [message for _, message, _ in backend.calls]
    expected_methods = ["log", "log"] if case.name == "exception" else [case.name] * 2
    assert methods == expected_methods, (
        "each emitter must use its compatible level call"
    )
    assert messages == [case.expected_message, case.plain_template], (
        "templates with and without arguments must be formatted once"
    )
    for _, _, kwargs in backend.calls:
        assert kwargs.get("extra") == {CORRELATION_FIELD: CORRELATION_ID}, (
            "the provider mapping must be forwarded as extra"
        )
        if case.name == "exception":
            assert kwargs.get("level") == "ERROR", "generic log must keep ERROR level"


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
    install_context_fields(monkeypatch, provider)
    backend = RecordingLogger()
    logger = handle(backend, context_fields=provider)

    _emit_formatted_and_plain(case, logger)

    assert len(backend.calls) == 2, "each emitter must call the backend once per call"
    for _, _, kwargs in backend.calls:
        assert "extra" not in kwargs, "records outside a request must stay unchanged"


@pytest.mark.parametrize(
    ("provider", "expected_method"),
    [
        pytest.param(
            lambda: {CORRELATION_FIELD: CORRELATION_ID},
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
    install_context_fields(monkeypatch, provider)
    backend = StrictExceptionLogger()

    episodic_logging.log_exception(
        handle(backend, context_fields=provider),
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
    assert kwargs.get("extra") == {CORRELATION_FIELD: CORRELATION_ID}, (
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
        return {CORRELATION_FIELD: CORRELATION_ID}

    install_context_fields(monkeypatch, provider)
    backend = RecordingLogger()
    logger = handle(backend, context_fields=provider)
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
        kwargs.get("extra") == {CORRELATION_FIELD: CORRELATION_ID}
        for _, _, kwargs in backend.calls
    ), "each emitted record must capture the provider value at emit time"


def test_configure_logging_without_provider_clears_ambient_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconfiguring without a provider stops attaching fields."""
    install_context_fields(
        monkeypatch,
        lambda: {CORRELATION_FIELD: CORRELATION_ID},
    )
    backend = RecordingLogger()
    logger = handle(
        backend,
        context_fields=lambda: {CORRELATION_FIELD: CORRELATION_ID},
    )
    episodic_logging._named_loggers.register_handle(logger)
    episodic_logging.configure_logging("INFO")

    episodic_logging.log_info(logger, "outside")

    assert "extra" not in backend.calls[0][2], (
        "configuration without a provider must disable ambient fields"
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
            context_fields=lambda: {CORRELATION_FIELD: CORRELATION_ID},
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
        f"{CORRELATION_FIELD}={CORRELATION_ID}"
    )
    assert captured.err.splitlines() == [expected_line], captured.err


def _raise_chained_error() -> None:
    """Raise a ValueError chained from a KeyError for traceback rendering."""

    def _raise_inner() -> None:
        """Raise the inner exception without a surrounding try block."""
        raise KeyError("inner")

    try:
        _raise_inner()
    except KeyError as cause:
        raise ValueError("outer") from cause


def test_configured_log_exception_renders_chained_traceback_and_identifier(
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Real logging output carries the identifier and both chained tracebacks."""
    import femtologging

    try:
        episodic_logging.configure_logging(
            "INFO",
            force=True,
            context_fields=lambda: {CORRELATION_FIELD: CORRELATION_ID},
        )
        logger = episodic_logging.get_logger("episodic.format.exception")
        try:
            _raise_chained_error()
        except ValueError:
            episodic_logging.log_exception(logger, "handler failed")
        femtologging.get_logger("episodic.format.exception").flush_handlers()
        femtologging.get_logger("root").flush_handlers()
        captured = capfd.readouterr()
    finally:
        episodic_logging.configure_logging("INFO", force=True)

    lines = captured.err.splitlines()
    assert lines[0] == (
        "episodic.format.exception [ERROR] handler failed "
        f"{CORRELATION_FIELD}={CORRELATION_ID}"
    ), captured.err
    assert "KeyError: 'inner'" in captured.err, captured.err
    assert "The above exception was the direct cause" in captured.err, captured.err
    assert captured.err.rstrip().endswith("ValueError: outer"), captured.err


class _ExceptionOnlyLogger:
    """Logger without a generic ``log`` entry point."""

    def __init__(self) -> None:
        """Initialize captured exception calls."""
        self.calls: list[tuple[str, dict[str, object]]] = []

    def exception(self, message: str, /, **kwargs: object) -> None:
        """Record the exception message and keywords."""
        self.calls.append((message, kwargs))


def test_log_exception_inlines_fields_when_backend_has_no_generic_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A logless backend still emits the identifier without a TypeError."""
    install_context_fields(
        monkeypatch,
        lambda: {CORRELATION_FIELD: CORRELATION_ID},
    )
    backend = _ExceptionOnlyLogger()

    episodic_logging.log_exception(
        handle(
            backend,
            context_fields=lambda: {CORRELATION_FIELD: CORRELATION_ID},
        ),
        "boom",
    )

    expected_calls = [
        (
            f"boom {CORRELATION_FIELD}={CORRELATION_ID}",
            {
                "exc_info": True,
                "stack_info": False,
            },
        ),
    ]
    assert backend.calls == expected_calls, backend.calls


class _RootLoggerSpy:
    """Record root-handler clearing attempted by test setup."""

    def __init__(self) -> None:
        """Start with no recorded clear calls."""
        self.clear_calls = 0

    def clear_handlers(self) -> None:
        """Record one attempt to clear real root handlers."""
        self.clear_calls += 1


def test_install_context_fields_leaves_root_handlers_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Installing test context must keep real root handlers and the provider."""
    root = _RootLoggerSpy()

    def _get_root_logger(name: str) -> _RootLoggerSpy:
        """Return the root logger spy for any lookup name."""
        del name
        return root

    monkeypatch.setattr(episodic_logging, "_get_femtologger", _get_root_logger)
    install_context_fields(
        monkeypatch,
        lambda: {CORRELATION_FIELD: CORRELATION_ID},
    )
    backend = RecordingLogger()

    episodic_logging.log_info(
        handle(
            backend,
            context_fields=lambda: {CORRELATION_FIELD: CORRELATION_ID},
        ),
        "inside",
    )

    assert root.clear_calls == 0, "test context setup must not clear root handlers"
    assert len(backend.calls) == 1, backend.calls
    method, message, kwargs = backend.calls[0]
    assert method == "info", method
    assert message == "inside", message
    assert kwargs == {
        "exc_info": None,
        "stack_info": False,
        "extra": {CORRELATION_FIELD: CORRELATION_ID},
    }, "the context provider must stay active"

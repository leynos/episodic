"""Port-owned formatter for the logging backend's default text output.

The formatter reproduces femtologging's default rendering
``"{logger} [{level}] {message}"`` byte for byte, including stack and
exception payloads, and appends ``request_correlation_id=<id>`` only when the
record's structured fields carry it. It also serializes structured JSON event
payloads for :mod:`episodic.logging`. Keeping formatting in its own module
holds the logging port inside the file-size ceiling.

Examples
--------
Format a record mapping without a correlation field:

>>> format_record({
...     "logger": "episodic.api",
...     "level": "INFO",
...     "message": "started",
...     "metadata": {"key_values": {}},
... })
'episodic.api [INFO] started'
"""

import collections.abc as cabc
import datetime as dt
import enum
import json
import typing as typ

_CORRELATION_FIELD = "request_correlation_id"
_LINE_SEPARATOR_ESCAPES = {
    "\n": "\\n",
    "\x0b": "\\u{b}",
    "\x0c": "\\u{c}",
    "\r": "\\r",
    "\x1c": "\\u{1c}",
    "\x1d": "\\u{1d}",
    "\x1e": "\\u{1e}",
    "\x85": "\\u{85}",
    "\u2028": "\\u{2028}",
    "\u2029": "\\u{2029}",
}
_CAUSE_SEPARATOR = (
    "\nThe above exception was the direct cause of the following exception:\n\n"
)
_CONTEXT_SEPARATOR = (
    "\nDuring handling of the above exception, another exception occurred:\n\n"
)
_MAX_NESTING_DEPTH = 128
_NESTING_TRUNCATED = "... exception nesting truncated ..."
_MEMBER_PREFIX = "  |     "


def _serialize_log_field(value: object) -> object:
    """Return a stable JSON-compatible representation for a log field."""
    match value:
        case enum.Enum():
            return value.value
        case dt.date() | dt.time():
            return value.isoformat()
        case _:
            return str(value)


def format_log_event(event_name: str, /, **fields: object) -> str:
    """Serialize one structured event as stable JSON text.

    The event name takes precedence over an ``event`` key in ``fields``.
    Common non-JSON values, including enums and date/time objects, use the
    same normalization as :func:`log_event`.

    Parameters
    ----------
    event_name : str
        Event name to store in the JSON ``"event"`` field.
    **fields : object
        Additional event fields to serialize.

    Returns
    -------
    str
        A sorted JSON object containing the event name and fields.

    Examples
    --------
    >>> format_log_event("generation.started", workflow_id="workflow-42")
    '{"event": "generation.started", "workflow_id": "workflow-42"}'
    """
    payload = {**fields, "event": event_name}
    return json.dumps(payload, default=_serialize_log_field, sort_keys=True)


def format_record(record: cabc.Mapping[str, object]) -> str:
    """Render one femtologging record mapping in the default text format."""
    logger = record.get("logger", "")
    level = record.get("level", "")
    message = _escape_message(_as_text(record.get("message", "")))
    line = f"{logger} [{level}] {message}"
    key_values = _key_values(record)
    if _CORRELATION_FIELD in key_values:
        line += f" {_CORRELATION_FIELD}={key_values[_CORRELATION_FIELD]}"
    parts = [line]
    stack = _optional_mapping(record.get("stack_info"))
    if stack is not None:
        parts.append("\n" + _render_stack(stack))
    exc_info = _optional_mapping(record.get("exc_info"))
    if exc_info is not None:
        parts.append("\n" + _render_exception(exc_info, 0))
    return "".join(parts)


def _as_text(value: object) -> str:
    """Return *value* as text for a rendered message."""
    return value if isinstance(value, str) else str(value)


def _key_values(record: cabc.Mapping[str, object]) -> cabc.Mapping[str, object]:
    """Return the record's structured key/value mapping, or an empty mapping."""
    metadata = _optional_mapping(record.get("metadata"))
    if metadata is None:
        return {}
    return _as_mapping(metadata.get("key_values"))


def _escape_message(message: str) -> str:
    """Escape the line separators that Python's ``splitlines`` recognises."""
    if not any(char in _LINE_SEPARATOR_ESCAPES for char in message):
        return message
    return "".join(_LINE_SEPARATOR_ESCAPES.get(char, char) for char in message)


def _optional_mapping(value: object) -> cabc.Mapping[str, object] | None:
    """Return *value* when it is a mapping, otherwise ``None``."""
    if isinstance(value, cabc.Mapping):
        return typ.cast("cabc.Mapping[str, object]", value)
    return None


def _as_mapping(value: object) -> cabc.Mapping[str, object]:
    """Return *value* when it is a mapping, otherwise an empty mapping."""
    mapping = _optional_mapping(value)
    return {} if mapping is None else mapping


def _mappings(value: object) -> list[cabc.Mapping[str, object]]:
    """Return the mapping entries of *value* when it is a list."""
    if not isinstance(value, list):
        return []
    mappings: list[cabc.Mapping[str, object]] = []
    for item in value:
        mapping = _optional_mapping(item)
        if mapping is not None:
            mappings.append(mapping)
    return mappings


def _truncation(payload: cabc.Mapping[str, object]) -> cabc.Mapping[str, object]:
    """Return the payload's truncation marker mapping."""
    return _as_mapping(payload.get("truncation"))


def _positive_int(mapping: cabc.Mapping[str, object], key: str) -> int:
    """Return a positive integer field from *mapping*, or zero."""
    value = mapping.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(value, 0)


def _frame_omission(truncation: cabc.Mapping[str, object]) -> str:
    """Render the omitted-frame marker, when frames were dropped."""
    omitted = _positive_int(truncation, "frames_omitted")
    if not omitted:
        return ""
    if truncation.get("frames_omitted_is_lower_bound") is True:
        return f"... at least {omitted} frames omitted ...\n"
    return f"... {omitted} earlier frames omitted ...\n"


_SUMMARY_RULES: tuple[tuple[str, bool, str], ...] = (
    ("message_truncated", False, "message truncated"),
    ("args_omitted", True, "{count} arguments omitted"),
    ("args_truncated", False, "argument representations truncated"),
    ("notes_omitted", True, "at least {count} notes omitted"),
    ("notes_truncated", False, "notes truncated"),
    ("failed_elements", True, "{count} elements omitted after conversion failures"),
    ("members_truncated", False, "exception group members truncated"),
    ("budget_exhausted", False, "capture budget exhausted"),
)


def _summary_details(truncation: cabc.Mapping[str, object]) -> list[str]:
    """Return the summary details for non-structural omissions."""
    details: list[str] = []
    for key, is_count, template in _SUMMARY_RULES:
        if is_count:
            count = _positive_int(truncation, key)
            if count:
                details.append(template.format(count=count))
        elif truncation.get(key) is True:
            details.append(template)
    return details


def _exception_summary(truncation: cabc.Mapping[str, object]) -> str:
    """Render the payload's summary marker for non-structural omissions."""
    details = _summary_details(truncation)
    if not details:
        return ""
    return f"... exception payload truncated ({'; '.join(details)}) ...\n"


def _render_frame(frame: cabc.Mapping[str, object]) -> str:
    """Render one captured stack frame, source line, and column underline."""
    filename = frame.get("filename", "<unknown>")
    lineno = frame.get("lineno", 0)
    function = frame.get("function", "<unknown>")
    output = f'  File "{filename}", line {lineno}, in {function}\n'
    source = frame.get("source_line")
    if not isinstance(source, str):
        return output
    trimmed = source.strip()
    if not trimmed:
        return output
    output += f"    {trimmed}\n"
    return output + _render_underline(frame, source)


def _render_underline(frame: cabc.Mapping[str, object], source: str) -> str:
    """Render the caret underline for a frame's source range."""
    colno = frame.get("colno")
    end_colno = frame.get("end_colno")
    if not isinstance(colno, int) or isinstance(colno, bool):
        return ""
    if not isinstance(end_colno, int) or isinstance(end_colno, bool):
        return ""
    leading = len(source) - len(source.lstrip())
    col_start = max(max(colno - 1, 0) - leading, 0)
    col_end = max(max(end_colno - 1, 0) - leading, 0)
    underline_len = max(col_end - col_start, 1)
    return "    " + " " * col_start + "^" * underline_len + "\n"


def _render_frames(payload: cabc.Mapping[str, object]) -> str:
    """Render all retained frames of a stack or exception payload."""
    return "".join(_render_frame(frame) for frame in _mappings(payload.get("frames")))


def _render_traceback_block(
    payload: cabc.Mapping[str, object],
    header: str,
    *,
    before_summary: str = "",
) -> str:
    """Render a traceback header, frames, optional middle, and summary."""
    truncation = _truncation(payload)
    return (
        header
        + _frame_omission(truncation)
        + _render_frames(payload)
        + before_summary
        + _exception_summary(truncation)
    )


def _render_stack(payload: cabc.Mapping[str, object]) -> str:
    """Render a captured stack payload."""
    return _render_traceback_block(
        payload,
        "Stack (most recent call last):\n",
    )


def _render_exception(payload: cabc.Mapping[str, object], depth: int) -> str:
    """Render an exception payload and its chained links at *depth*."""
    type_name = payload.get("type_name", "Exception")
    message = payload.get("message", "")
    module = payload.get("module")
    prefix = f"{module}.{type_name}" if isinstance(module, str) else f"{type_name}"
    middle = f"{prefix}: {message}\n"
    notes = payload.get("notes")
    if isinstance(notes, list):
        middle += "".join(f"  {note}\n" for note in notes if isinstance(note, str))
    middle += _render_group(payload, depth)
    return _render_chain(payload, depth) + _render_traceback_block(
        payload,
        "Traceback (most recent call last):\n",
        before_summary=middle,
    )


def _displayed_context(
    payload: cabc.Mapping[str, object],
    cause: cabc.Mapping[str, object] | None,
    context: cabc.Mapping[str, object] | None,
) -> cabc.Mapping[str, object] | None:
    """Return the context exception when the chain renders it."""
    if context is None or cause is not None:
        return None
    if payload.get("suppress_context") is True:
        return None
    return context


def _render_chain(payload: cabc.Mapping[str, object], depth: int) -> str:
    """Render the retained cause or context link and its omission markers."""
    cause = _optional_mapping(payload.get("cause"))
    context = _optional_mapping(payload.get("context"))
    displayed_context = _displayed_context(payload, cause, context)
    output = ""
    if cause is not None:
        output += _render_predecessor(cause, depth) + _CAUSE_SEPARATOR
    elif displayed_context is not None:
        output += _render_predecessor(displayed_context, depth) + _CONTEXT_SEPARATOR
    truncation = _truncation(payload)
    if truncation.get("cause_omitted") is True and cause is None:
        output += "... exception cause omitted ...\n\n"
    if truncation.get("context_omitted") is True and displayed_context is None:
        output += "... exception context omitted ...\n\n"
    return output


def _render_predecessor(payload: cabc.Mapping[str, object], depth: int) -> str:
    """Render a linked exception unless the nesting budget is spent."""
    next_depth = depth + 1
    if next_depth > _MAX_NESTING_DEPTH:
        return _NESTING_TRUNCATED + "\n"
    return _render_exception(payload, next_depth)


def _render_group(payload: cabc.Mapping[str, object], depth: int) -> str:
    """Render the members of an exception group."""
    truncation = _truncation(payload)
    nested = _mappings(payload.get("exceptions"))
    omitted = _positive_int(truncation, "exceptions_omitted")
    if not nested and not omitted:
        return ""
    output = "  |\n"
    next_depth = depth + 1
    for index, member in enumerate(nested, start=1):
        output += f"  +---- [{index}] "
        if next_depth > _MAX_NESTING_DEPTH:
            child = _NESTING_TRUNCATED + "\n"
        else:
            child = _render_exception(member, next_depth)
        output += _indent_member(child)
    if omitted:
        qualifier = (
            "at least "
            if truncation.get("exceptions_omitted_is_lower_bound") is True
            else ""
        )
        output += f"  ... and {qualifier}{omitted} more exceptions ...\n"
    return output


def _indent_member(text: str) -> str:
    """Prefix every physical line of an exception-group member."""
    if not text:
        return ""
    lines: list[str] = []
    current: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if text.startswith("\r\n", index):
            lines.append(_MEMBER_PREFIX + "".join(current) + "\n")
            current = []
            index += 2
        elif char == "\n":
            lines.append(_MEMBER_PREFIX + "".join(current) + "\n")
            current = []
            index += 1
        else:
            current.append(char)
            index += 1
    if current:
        lines.append(_MEMBER_PREFIX + "".join(current) + "\n")
    return "".join(lines)

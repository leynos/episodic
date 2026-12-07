"""Utilities for metadata-aware asyncio task creation.

This module centralizes task creation so asynchronous orchestration can attach
consistent metadata for custom event-loop task factories while preserving safe
behaviour when no factory is installed. Validation helpers are pure: they raise
typed errors carrying structured diagnostics, and a reporter at the public
boundary logs and counts each failure before re-raising the original error.

Callers that need production telemetry build a :class:`TaskCreator` with
:func:`build_task_creator` and use its methods directly, as
``IngestionPipeline`` does. The legacy ``create_task`` and
``create_task_in_group`` helpers build a creator with an inert metrics sink per
call.
"""

import asyncio
import dataclasses as dc
import typing as typ

from episodic.asyncio_task_validation import (
    TaskValidationMetricsPort,
    _NoopTaskValidationMetrics,
    _TaskValidationContext,
    _TaskValidationReporter,
    _TaskValidationTypeError,
    _TaskValidationValueError,
)
from episodic.logging import get_logger

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import contextvars as cv

TASK_METADATA_KWARG = "episodic_task_metadata"
_TASK_METADATA_KEYS = frozenset({"operation_name", "correlation_id", "priority_hint"})


class TaskMetadata(typ.TypedDict, total=False):
    """Optional metadata attached to task-factory task creation kwargs."""

    operation_name: str
    correlation_id: str
    priority_hint: int


class TaskCreateKwargs(typ.TypedDict, total=False):
    """Supported kwargs for metadata-aware task creation helpers."""

    name: str | None
    context: cv.Context | None
    eager_start: bool | None
    metadata: TaskMetadata | None


_TASK_CREATE_KWARGS_KEYS = frozenset({"name", "context", "eager_start", "metadata"})


def _validate_string_metadata_field(
    metadata: TaskMetadata,
    field_name: str,
) -> str | None:
    """Validate one optional string metadata field."""
    value = metadata.get(field_name)
    if value is None:
        return None
    if not isinstance(value, str):
        msg = (
            f"Task metadata {field_name!r} must be a string, "
            f"got {type(value).__name__!r}."
        )
        raise _TaskValidationTypeError(
            msg,
            _TaskValidationContext(
                validation_kind="metadata_field_type",
                field_name=field_name,
                expected_type="str",
                actual_type=type(value).__name__,
            ),
        )
    if not value:
        msg = f"Task metadata {field_name!r} must be a non-empty string."
        raise _TaskValidationValueError(
            msg,
            _TaskValidationContext(
                validation_kind="metadata_field_empty",
                field_name=field_name,
                expected_type="non-empty str",
                actual_type="empty str",
            ),
        )
    return value


def _validate_priority_hint_field(metadata: TaskMetadata) -> int | None:
    """Validate the optional integer priority hint field."""
    priority_hint = metadata.get("priority_hint")
    if priority_hint is None:
        return None
    if isinstance(priority_hint, bool) or not isinstance(priority_hint, int):
        msg = "Task metadata 'priority_hint' must be an integer."
        raise _TaskValidationTypeError(
            msg,
            _TaskValidationContext(
                validation_kind="metadata_field_type",
                field_name="priority_hint",
                expected_type="int",
                actual_type=type(priority_hint).__name__,
            ),
        )
    return priority_hint


def _validate_task_metadata(metadata: TaskMetadata) -> TaskMetadata | None:
    """Validate metadata shape and return a narrowed typed payload."""
    unsupported_keys = set(metadata) - _TASK_METADATA_KEYS
    if unsupported_keys:
        ordered_keys = tuple(sorted(unsupported_keys, key=repr))
        keys = ", ".join(repr(key) for key in ordered_keys)
        msg = f"Unsupported task metadata keys: {keys}"
        raise _TaskValidationValueError(
            msg,
            _TaskValidationContext(
                validation_kind="unsupported_metadata_keys",
                unexpected_keys=ordered_keys,
                expected_keys=tuple(sorted(_TASK_METADATA_KEYS)),
            ),
        )

    validated: TaskMetadata = {}
    operation_name = _validate_string_metadata_field(metadata, "operation_name")
    if operation_name is not None:
        validated["operation_name"] = operation_name

    correlation_id = _validate_string_metadata_field(metadata, "correlation_id")
    if correlation_id is not None:
        validated["correlation_id"] = correlation_id

    priority_hint = _validate_priority_hint_field(metadata)
    if priority_hint is not None:
        validated["priority_hint"] = priority_hint

    return validated or None


def _validate_task_create_kwargs(
    kwargs: cabc.Mapping[str, object],
) -> TaskCreateKwargs:
    """Validate accepted task-creation kwargs and return a typed payload."""
    unexpected_keys = set(kwargs) - _TASK_CREATE_KWARGS_KEYS
    if unexpected_keys:
        ordered_keys = tuple(sorted(unexpected_keys, key=repr))
        keys = ", ".join(sorted(unexpected_keys, key=repr))
        msg = f"Unsupported task creation kwargs: {keys}"
        raise _TaskValidationTypeError(
            msg,
            _TaskValidationContext(
                validation_kind="unsupported_task_kwargs",
                unexpected_keys=ordered_keys,
                expected_keys=tuple(sorted(_TASK_CREATE_KWARGS_KEYS)),
            ),
        )
    return typ.cast("TaskCreateKwargs", dict(kwargs))


def _validated_task_kwargs(
    kwargs: cabc.Mapping[str, object],
) -> TaskCreateKwargs:
    """Validate task-creation kwargs and their nested metadata."""
    task_kwargs = _validate_task_create_kwargs(kwargs)
    metadata = task_kwargs.get("metadata")
    if metadata is not None:
        task_kwargs["metadata"] = _validate_task_metadata(metadata)
    return task_kwargs


def _validated_task_kwargs_reported(
    reporter: _TaskValidationReporter,
    kwargs: cabc.Mapping[str, object],
) -> TaskCreateKwargs:
    """Validate kwargs, reporting any failure before re-raising it."""
    task_name = typ.cast("str | None", kwargs.get("name"))
    try:
        return _validated_task_kwargs(kwargs)
    except (_TaskValidationTypeError, _TaskValidationValueError) as error:
        reporter.report(task_name, error)
        # Keep the public contract on the exact built-in exception type.
        public_type = (
            ValueError if isinstance(error, _TaskValidationValueError) else TypeError
        )
        raise public_type(str(error)) from error


def _require_coroutine[T](
    coro: cabc.Coroutine[object, object, T],
) -> cabc.Coroutine[object, object, T]:
    """Return the coroutine, rejecting other positional values."""
    if not asyncio.iscoroutine(coro):
        msg = "coro must be a coroutine object."
        raise TypeError(msg)
    return coro


def _require_task_group(task_group: asyncio.TaskGroup) -> asyncio.TaskGroup:
    """Return the task group, rejecting other positional values."""
    if not isinstance(task_group, asyncio.TaskGroup):
        msg = "task_group must be an asyncio.TaskGroup."
        raise TypeError(msg)
    return task_group


def _create_validated_task[T](
    coro: cabc.Coroutine[object, object, T],
    task_kwargs: TaskCreateKwargs,
    *,
    task_group: asyncio.TaskGroup | None = None,
) -> asyncio.Task[T]:
    """Create a task from already validated task kwargs."""
    loop = asyncio.get_running_loop()
    task_creator = (
        task_group.create_task if task_group is not None else loop.create_task
    )
    return _create_with_optional_metadata(
        loop=loop,
        task_creator=typ.cast("cabc.Callable[..., asyncio.Task[T]]", task_creator),
        coro=coro,
        task_kwargs=task_kwargs,
    )


@dc.dataclass(frozen=True, slots=True)
class TaskCreator:
    """Create tasks and report validation failures through explicit ports."""

    reporter: _TaskValidationReporter

    def create_task[T](
        self,
        coro: cabc.Coroutine[object, object, T],
        /,
        **kwargs: typ.Unpack[TaskCreateKwargs],
    ) -> asyncio.Task[T]:
        """Create an asyncio task with optional task-factory metadata."""
        task_kwargs = _validated_task_kwargs_reported(self.reporter, kwargs)
        return _create_validated_task(_require_coroutine(coro), task_kwargs)

    def create_task_in_group[T](
        self,
        task_group: asyncio.TaskGroup,
        coro: cabc.Coroutine[object, object, T],
        /,
        **kwargs: typ.Unpack[TaskCreateKwargs],
    ) -> asyncio.Task[T]:
        """Create a task in `task_group` with optional task-factory metadata."""
        return _create_validated_task(
            coro,
            _validated_task_kwargs_reported(self.reporter, kwargs),
            task_group=_require_task_group(task_group),
        )


def build_task_creator(
    metrics: TaskValidationMetricsPort | None = None,
) -> TaskCreator:
    """Build a task creator that reports validation failures.

    Parameters
    ----------
    metrics : TaskValidationMetricsPort | None
        Sink for validation-failure counters. ``None`` uses the no-op sink.

    Returns
    -------
    TaskCreator
        Creator whose reporter logs through the module logger and counts
        through ``metrics``.

    Examples
    --------
    Build a creator with the no-op metrics sink for embedding:

    >>> build_task_creator()  # doctest: +SKIP
    """
    return TaskCreator(
        reporter=_TaskValidationReporter(
            logger=get_logger(__name__),
            metrics=_NoopTaskValidationMetrics() if metrics is None else metrics,
        )
    )


def _create_with_optional_metadata[T](
    *,
    loop: asyncio.AbstractEventLoop,
    task_creator: cabc.Callable[..., asyncio.Task[T]],
    coro: cabc.Coroutine[object, object, T],
    task_kwargs: TaskCreateKwargs,
) -> asyncio.Task[T]:
    """Create a task and forward metadata only when a task factory is present."""
    name = task_kwargs.get("name")
    context = task_kwargs.get("context")
    eager_start = task_kwargs.get("eager_start")
    validated_metadata = task_kwargs.get("metadata")

    if validated_metadata is None or loop.get_task_factory() is None:
        return task_creator(
            coro,
            name=name,
            context=context,
            eager_start=eager_start,
        )

    return task_creator(
        coro,
        name=name,
        context=context,
        eager_start=eager_start,
        **{TASK_METADATA_KWARG: validated_metadata},
    )


def create_task[T](
    coro: cabc.Coroutine[object, object, T],
    /,
    **kwargs: typ.Unpack[TaskCreateKwargs],
) -> asyncio.Task[T]:
    """Create an asyncio task with optional task-factory metadata."""
    task_creator = build_task_creator()
    return task_creator.create_task(coro, **kwargs)


def create_task_in_group[T](
    task_group: asyncio.TaskGroup,
    coro: cabc.Coroutine[object, object, T],
    /,
    **kwargs: typ.Unpack[TaskCreateKwargs],
) -> asyncio.Task[T]:
    """Create a task in `task_group` with optional task-factory metadata."""
    task_creator = build_task_creator()
    return task_creator.create_task_in_group(task_group, coro, **kwargs)
